"""The two Lambda functions every contact flow of the pattern invokes."""

from aws_cdk import (
    Duration,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    aws_lambda as _lambda,
)
from constructs import Construct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .instance import ConnectInstance, depend_on_instance


def _allow_contact_flows_to_invoke(
        scope: Construct,
        instance: ConnectInstance,
        function: _lambda.Function,
) -> None:
    """Let the instance invoke the function and list it in the flow designer."""
    function.add_permission(
        "AllowConnectInvoke",
        principal=iam.ServicePrincipal("connect.amazonaws.com"),
        source_arn=instance.attr_arn,
        action="lambda:InvokeFunction",
    )

    association = connect.CfnIntegrationAssociation(
        scope, f"{function.node.id}Association",
        instance_id=instance.attr_arn,
        integration_arn=function.function_arn,
        integration_type="LAMBDA_FUNCTION",
    )

    depend_on_instance(instance, association)
    association.node.add_dependency(function)


def create_session_data_updater(scope: Construct, instance: ConnectInstance) -> _lambda.Function:
    """Function that copies the parameters of its "Invoke Lambda" block into the
    AI agent session, where prompts read them as ``{{$.Custom.<key>}}``."""
    stack = Stack.of(scope)

    function = _lambda.Function(
        scope, "FuncUpdateSessionData",
        runtime=LAMBDA_RUNTIME,
        handler="index.handler",
        code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_update_session_data")),
        timeout=Duration.seconds(8),
        memory_size=256,
    )

    function.add_to_role_policy(
        iam.PolicyStatement(
            actions=["connect:DescribeContact"],
            resources=[f"{instance.attr_arn}/contact/*"],
        )
    )

    function.add_to_role_policy(
        iam.PolicyStatement(
            actions=["wisdom:UpdateSessionData"],
            resources=[
                f"arn:aws:wisdom:{stack.region}:{stack.account}:assistant/*",
                f"arn:aws:wisdom:{stack.region}:{stack.account}:session/*/*",
            ],
        )
    )

    _allow_contact_flows_to_invoke(scope, instance, function)

    return function


def create_country_code_extractor(
        scope: Construct,
        instance: ConnectInstance,
        fallback_country_code: str,
) -> _lambda.Function:
    """Function that returns which of a flow's country calling codes the
    customer's number starts with, or a fallback when the number is missing,
    malformed or from another country.

    Each flow tells it which codes it has a language row for and which is the
    fallback; ``fallback_country_code`` is only used when a flow does not."""
    function = _lambda.Function(
        scope, "FuncExtractCountryCode",
        runtime=LAMBDA_RUNTIME,
        handler="index.handler",
        code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_extract_country_code")),
        timeout=Duration.seconds(8),
        memory_size=256,
        environment={
            "FALLBACK_COUNTRY_CODE": fallback_country_code,
        },
    )

    _allow_contact_flows_to_invoke(scope, instance, function)

    return function
