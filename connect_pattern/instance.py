"""The Connect instance and what hangs directly off it: the Customer Profiles
domain, the phone number, the escalation queue with the routing profile that
serves it, the admin user, and the lookup of what every instance comes with
(profiles, prompts)."""

from dataclasses import dataclass
from typing import Optional, Tuple, Union

from aws_cdk import (
    CfnParameter,
    CfnResource,
    CustomResource,
    Duration,
    Fn,
    RemovalPolicy,
    Stack,
    aws_connect as connect,
    aws_customerprofiles as profiles,
    aws_iam as iam,
    aws_kms as kms,
    aws_lambda as _lambda,
    custom_resources as cr,
)
from constructs import Construct, IConstruct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .props import ConnectPatternProps

# Name of the stack parameter that asks for the admin user's password.
ADMIN_PASSWORD_PARAMETER = "ConnectAdminPassword"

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


def deployment_id(scope: Construct) -> str:
    """Eight characters that are different in every deployment and stay the
    same for the life of one: the start of the unique part of the stack ID
    (``arn:aws:cloudformation:<region>:<account>:stack/<name>/<unique part>``)."""
    unique_part = Fn.select(2, Fn.split("/", Stack.of(scope).stack_id))

    return Fn.select(0, Fn.split("-", unique_part))


def create_instance(scope: Construct, props: ConnectPatternProps.Instance) -> ConnectInstance:
    if props.arn is not None:
        return ImportedInstance(
            attr_arn=props.arn,
            attr_id=props.arn.split("/")[-1],
            instance_alias=props.alias,
        )

    alias = f"{props.alias}-{deployment_id(scope)}" if props.unique_alias_suffix else props.alias

    return connect.CfnInstance(
        scope, "ConnectInstance",
        identity_management_type="CONNECT_MANAGED",
        instance_alias=alias,
        attributes=props.attributes,
    )


def create_customer_profiles_domain(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.Instance,
) -> Tuple[profiles.CfnDomain, kms.Key]:
    """Create the Customer Profiles domain and link it to the instance, so the
    flow's "Get profile" block can look the caller up. Returns the domain and
    the key its profiles are encrypted with."""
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

    return domain, key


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


def create_instance_finder(scope: Construct, instance: ConnectInstance) -> cr.Provider:
    """Provider of the custom resource that finds, by name, something every
    instance is created with: a security profile, a routing profile or a
    prompt. They have no fixed ARN and CloudFormation cannot look them up, so
    a function lists them and picks the one asked for."""
    function = _lambda.Function(
        scope, "ProfileFinderFn",
        runtime=LAMBDA_RUNTIME,
        architecture=_lambda.Architecture.ARM_64,
        handler="index.handler",
        code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_find_profile")),
        timeout=Duration.minutes(1),
    )

    function.add_to_role_policy(
        iam.PolicyStatement(
            actions=[
                "connect:ListSecurityProfiles",
                "connect:ListRoutingProfiles",
                "connect:ListPrompts",
            ],
            resources=instance_resources(instance),
        )
    )

    return cr.Provider(scope, "ProfileFinder", on_event_handler=function)


def find_in_instance(
        scope: Construct,
        construct_id: str,
        instance: ConnectInstance,
        finder: cr.Provider,
        kind: str,
        name: str,
        resource_type: str = "Custom::ConnectProfile",
) -> str:
    """ARN of what the instance has of that kind ("SecurityProfile",
    "RoutingProfile" or "Prompt") under that name."""
    lookup = CustomResource(
        scope, construct_id,
        service_token=finder.service_token,
        resource_type=resource_type,
        properties={
            "InstanceId": instance.attr_id,
            "Kind": kind,
            "Name": name,
        },
    )

    depend_on_instance(instance, lookup)

    # The function that lists, with its permissions, before anything is looked
    # up: also when a deployment adds a lookup and a permission together.
    lookup.node.add_dependency(finder.on_event_handler)

    return lookup.get_att_string("Arn")


def _ask_for_admin_password(scope: Construct) -> str:
    """Add a parameter to the stack, so the password is given at deploy time
    and is never written in the code or shown in the template."""
    parameter = CfnParameter(
        scope, "AdminPassword",
        type="String",
        no_echo=True,
        description="Password of the Connect admin user.",
        # What Connect itself requires of a password.
        allowed_pattern=r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)\S{8,64}$",
        constraint_description=(
            "Password must be 8-64 characters, without spaces, and contain at least "
            "one uppercase letter, one lowercase letter, and one number."
        ),
    )

    # A fixed name, instead of one derived from the construct's path, so the
    # deploy command is the same for everyone.
    parameter.override_logical_id(ADMIN_PASSWORD_PARAMETER)

    return parameter.value_as_string


def create_admin_user(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.AdminUser,
        finder: cr.Provider,
        routing_profile: Optional[connect.CfnRoutingProfile] = None,
) -> connect.CfnUser:
    """Create a user with the built-in Admin security profile.

    With ``routing_profile`` the user also takes the contacts of that profile's
    queues; otherwise the user gets the instance's basic routing profile.
    Without a password in ``props``, the stack asks for one when it is deployed.
    """
    password = props.password.unsafe_unwrap() if props.password else _ask_for_admin_password(scope)

    security_profile_arn = find_in_instance(
        scope, "AdminSecurityProfile", instance, finder,
        kind="SecurityProfile",
        name=ADMIN_SECURITY_PROFILE,
    )

    if routing_profile:
        routing_profile_arn = routing_profile.attr_routing_profile_arn
    else:
        routing_profile_arn = find_in_instance(
            scope, "BasicRoutingProfile", instance, finder,
            kind="RoutingProfile",
            name=BASIC_ROUTING_PROFILE,
        )

    return connect.CfnUser(
        scope, "AdminUser",
        instance_arn=instance.attr_arn,
        username=props.username,
        password=password,
        identity_info=connect.CfnUser.UserIdentityInfoProperty(first_name="Admin", last_name="User"),
        phone_config=connect.CfnUser.UserPhoneConfigProperty(phone_type="SOFT_PHONE", auto_accept=True),
        routing_profile_arn=routing_profile_arn,
        security_profile_arns=[security_profile_arn],
    )
