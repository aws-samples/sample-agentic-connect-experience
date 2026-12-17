"""The Connect instance and what hangs directly off it: the Customer Profiles
domain, the phone number, the escalation queue with the routing profile that
serves it, and the admin user."""

from dataclasses import dataclass
from typing import Optional, Union

from aws_cdk import (
    CfnResource,
    RemovalPolicy,
    aws_connect as connect,
    aws_customerprofiles as profiles,
    aws_iam as iam,
    aws_kms as kms,
    custom_resources as cr,
)
from constructs import Construct, IConstruct

from .props import ConnectPatternProps

# Profiles every Connect instance is created with.
ADMIN_SECURITY_PROFILE = "Admin"
BASIC_ROUTING_PROFILE = "Basic Routing Profile"


@dataclass(frozen=True)
class ImportedInstance:
    """An instance that already exists. Carries the attributes of
    ``connect.CfnInstance`` the pattern reads, so both can be used alike."""

    attr_arn: str
    attr_id: str
    instance_alias: str


ConnectInstance = Union[connect.CfnInstance, ImportedInstance]


def depend_on_instance(instance: ConnectInstance, *dependents: IConstruct) -> None:
    """Make ``dependents`` wait for the instance when this stack creates it."""
    if isinstance(instance, CfnResource):
        for dependent in dependents:
            dependent.node.add_dependency(instance)


def instance_resources(instance: ConnectInstance) -> list:
    """IAM resources for "this instance and everything in it"."""
    return [instance.attr_arn, f"{instance.attr_arn}/*"]


def create_instance(scope: Construct, props: ConnectPatternProps.Instance) -> ConnectInstance:
    if props.arn is not None:
        return ImportedInstance(
            attr_arn=props.arn,
            attr_id=props.arn.split("/")[-1],
            instance_alias=props.alias,
        )

    return connect.CfnInstance(
        scope, "ConnectInstance",
        identity_management_type="CONNECT_MANAGED",
        instance_alias=props.alias,
        attributes=props.attributes,
    )


def create_customer_profiles_domain(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.Instance,
) -> profiles.CfnDomain:
    """Create the Customer Profiles domain and link it to the instance, so the
    flow's "Get profile" block can look the caller up."""
    domain_name = f"amazon-connect-{instance.instance_alias}-domain"

    key = kms.Key(
        scope, "ProfilesKey",
        enable_key_rotation=True,
        removal_policy=RemovalPolicy.DESTROY,
    )

    domain = profiles.CfnDomain(
        scope, "CustomerProfilesDomain",
        domain_name=domain_name,
        default_expiration_days=props.default_domain_expiration_days,
        default_encryption_key=key.key_arn,
        rule_based_matching=props.domain_rule_based_matching,
    )

    # Link the domain to the instance, so contact records feed the profiles.
    integration = profiles.CfnIntegration(
        scope, "CustomerProfilesIntegration",
        domain_name=domain_name,
        object_type_name="CTR",
        uri=instance.attr_arn,
    )

    integration.node.add_dependency(domain)
    depend_on_instance(instance, domain)

    return domain


def claim_phone_number(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.PhoneNumber,
) -> connect.CfnPhoneNumber:
    phone_number = connect.CfnPhoneNumber(
        scope, "PhoneNumber",
        target_arn=instance.attr_arn,
        type=props.type,
        country_code=props.country_code,
    )

    depend_on_instance(instance, phone_number)

    return phone_number


def create_escalation_queue(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.EscalationQueue,
) -> connect.CfnQueue:
    hours_of_operation = connect.CfnHoursOfOperation(
        scope, "EscalationQueueHoursOfOperation",
        instance_arn=instance.attr_arn,
        name="Escalation queue hours of operation",
        time_zone=props.time_zone,
        config=props.config,
    )

    queue = connect.CfnQueue(
        scope, "EscalationQueue",
        instance_arn=instance.attr_arn,
        name=props.name,
        hours_of_operation_arn=hours_of_operation.attr_hours_of_operation_arn,
    )

    depend_on_instance(instance, queue)

    return queue


def create_escalation_routing_profile(
        scope: Construct,
        instance: ConnectInstance,
        queue: connect.CfnQueue,
) -> connect.CfnRoutingProfile:
    """Routing profile for the people who take escalated contacts. A queue is
    only served by the users whose routing profile contains it."""
    return connect.CfnRoutingProfile(
        scope, "EscalationRoutingProfile",
        instance_arn=instance.attr_arn,
        name=f"{queue.name} agents",
        description="Takes the contacts that AI agents escalate to a person.",
        default_outbound_queue_arn=queue.attr_queue_arn,
        media_concurrencies=[
            connect.CfnRoutingProfile.MediaConcurrencyProperty(channel="VOICE", concurrency=1),
        ],
        queue_configs=[
            connect.CfnRoutingProfile.RoutingProfileQueueConfigProperty(
                delay=0,
                priority=1,
                queue_reference=connect.CfnRoutingProfile.RoutingProfileQueueReferenceProperty(
                    channel="VOICE",
                    queue_arn=queue.attr_queue_arn,
                ),
            ),
        ],
    )


def _find_by_name(
        scope: Construct,
        construct_id: str,
        instance: ConnectInstance,
        action: str,
        name: str,
        output_path: str,
) -> str:
    """ARN of a built-in profile of the instance. CloudFormation cannot look a
    profile up by name, so one SDK call does it at deploy time."""
    lookup = cr.AwsCustomResource(
        scope, construct_id,
        # Also runs on create.
        on_update=cr.AwsSdkCall(
            service="Connect",
            action=action,
            parameters={
                "InstanceId": instance.attr_id,
                "SearchCriteria": {
                    "StringCondition": {"FieldName": "name", "Value": name, "ComparisonType": "EXACT"},
                },
            },
            physical_resource_id=cr.PhysicalResourceId.of(f"{action}-{name}"),
            output_paths=[output_path],
        ),
        policy=cr.AwsCustomResourcePolicy.from_statements([
            iam.PolicyStatement(
                actions=[f"connect:{action[0].upper()}{action[1:]}"],
                resources=instance_resources(instance),
            ),
        ]),
    )

    depend_on_instance(instance, lookup)

    return lookup.get_response_field(output_path)


def create_admin_user(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.AdminUser,
        routing_profile: Optional[connect.CfnRoutingProfile] = None,
) -> connect.CfnUser:
    """Create a user with the built-in Admin security profile.

    With ``routing_profile`` the user also takes the contacts of that profile's
    queues; otherwise the user gets the instance's basic routing profile.
    """
    security_profile_arn = _find_by_name(
        scope, "AdminSecurityProfile", instance,
        action="searchSecurityProfiles",
        name=ADMIN_SECURITY_PROFILE,
        output_path="SecurityProfiles.0.Arn",
    )

    if routing_profile:
        routing_profile_arn = routing_profile.attr_routing_profile_arn
    else:
        routing_profile_arn = _find_by_name(
            scope, "BasicRoutingProfile", instance,
            action="searchRoutingProfiles",
            name=BASIC_ROUTING_PROFILE,
            output_path="RoutingProfiles.0.RoutingProfileArn",
        )

    return connect.CfnUser(
        scope, "AdminUser",
        instance_arn=instance.attr_arn,
        username=props.username,
        password=props.password.unsafe_unwrap(),
        identity_info=connect.CfnUser.UserIdentityInfoProperty(first_name="Admin", last_name="User"),
        phone_config=connect.CfnUser.UserPhoneConfigProperty(phone_type="SOFT_PHONE", auto_accept=True),
        routing_profile_arn=routing_profile_arn,
        security_profile_arns=[security_profile_arn],
    )
