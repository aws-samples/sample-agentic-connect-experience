"""The Connect AI agents assistant (CloudFormation namespace ``AWS::Wisdom``)
and the knowledge bases attached to it."""

from typing import Tuple

from aws_cdk import (
    RemovalPolicy,
    aws_appintegrations as appintegrations,
    aws_connect as connect,
    aws_iam as iam,
    aws_kms as kms,
    aws_s3 as s3,
    aws_wisdom as wisdom,
)
from constructs import Construct

from .instance import ConnectInstance, depend_on_instance


def create_assistant(
        scope: Construct,
        instance: ConnectInstance,
) -> Tuple[wisdom.CfnAssistant, connect.CfnIntegrationAssociation]:
    """Create the assistant and associate it with the instance. AI prompts can
    only be created once the association exists, so it is returned too."""
    assistant = wisdom.CfnAssistant(
        scope, "WisdomAssistant",
        name=f"{instance.instance_alias}-assistant",
        type="AGENT",
    )

    association = connect.CfnIntegrationAssociation(
        scope, "WisdomAssociation",
        instance_id=instance.attr_arn,
        integration_arn=assistant.attr_assistant_arn,
        integration_type="WISDOM_ASSISTANT",
    )

    depend_on_instance(instance, association)

    return assistant, association


def add_s3_knowledge_base(
        scope: Construct,
        assistant: wisdom.CfnAssistant,
        bucket: s3.IBucket,
        name: str,
) -> wisdom.CfnAssistantAssociation:
    """Turn the documents of an S3 bucket into a knowledge base of the assistant.

    Returns the assistant association, whose ID is what the ``Retrieve`` tool
    of an agent is bound to.
    """
    app_integrations = iam.ServicePrincipal("app-integrations.amazonaws.com")

    key = kms.Key(
        scope, "Key",
        enable_key_rotation=True,
        removal_policy=RemovalPolicy.DESTROY,
    )

    key.add_to_resource_policy(iam.PolicyStatement(
        principals=[app_integrations],
        actions=[
            "kms:Decrypt",
            "kms:GenerateDataKey*",
            "kms:CreateGrant",
            "kms:DescribeKey",
        ],
        resources=["*"],
    ))

    bucket.add_to_resource_policy(iam.PolicyStatement(
        sid="AllowAppIntegrationsRead",
        principals=[app_integrations],
        actions=["s3:*"],
        resources=[
            bucket.bucket_arn,
            bucket.arn_for_objects("*"),
        ],
    ))

    data_integration = appintegrations.CfnDataIntegration(
        scope, "S3DataIntegration",
        name=name,
        kms_key=key.key_arn,
        source_uri=f"s3://{bucket.bucket_name}",
    )

    if bucket.policy:
        data_integration.node.add_dependency(bucket.policy)

    knowledge_base = wisdom.CfnKnowledgeBase(
        scope, "KnowledgeBase",
        name=name,
        knowledge_base_type="EXTERNAL",
        server_side_encryption_configuration=(
            wisdom.CfnKnowledgeBase.ServerSideEncryptionConfigurationProperty(
                kms_key_id=key.key_arn,
            )
        ),
        source_configuration=wisdom.CfnKnowledgeBase.SourceConfigurationProperty(
            app_integrations=wisdom.CfnKnowledgeBase.AppIntegrationsConfigurationProperty(
                app_integration_arn=data_integration.attr_data_integration_arn,
            ),
        ),
    )

    # Once deployed, nothing above can change: when CloudFormation updates a
    # knowledge base it also tries to update the association below, which
    # fails ("Update operation is not supported") and rolls the stack back.
    return wisdom.CfnAssistantAssociation(
        scope, "Association",
        assistant_id=assistant.attr_assistant_id,
        association_type="KNOWLEDGE_BASE",
        association=wisdom.CfnAssistantAssociation.AssociationDataProperty(
            knowledge_base_id=knowledge_base.attr_knowledge_base_id,
        ),
    )
