"""Lambda functions as MCP tools of an AI agent.

Each function gets its own Bedrock AgentCore Gateway. The gateway is registered
in the instance as an ``MCP_SERVER`` application, which is what makes its tools
selectable on an AI agent and grantable through a security profile.
"""

from dataclasses import dataclass
from typing import Any, Dict

from aws_cdk import (
    CfnTag,
    CustomResource,
    Duration,
    Stack,
    aws_appintegrations as appintegrations,
    aws_bedrockagentcore as agentcore,
    aws_connect as connect,
    aws_iam as iam,
    aws_lambda as _lambda,
    custom_resources as cr,
)
from constructs import Construct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .instance import ConnectInstance, depend_on_instance
from .props import ConnectPatternProps


@dataclass(frozen=True)
class RegisteredMcpTool:
    """A tool once its gateway exists and is known to the instance."""

    # Name of the tool inside the gateway: "<target name>___<tool name>".
    tool_name: str
    function: _lambda.Function
    gateway: agentcore.Gateway
    # Where the gateway has the tool. An agent that uses the tool waits for it.
    target: agentcore.GatewayTarget
    # AI agents and security profiles that use the tool must wait for this.
    association: connect.CfnIntegrationAssociation
    # What the tool does and what it takes, as its schema file says.
    description: str
    input_schema: Dict[str, Any]


def create_gateway_audience_updater(scope: Construct) -> cr.Provider:
    """Provider of the custom resource that sets a gateway's allowed audience
    to the gateway's own ID.

    The allowed audience has to be the gateway's ID, which does not exist until
    the gateway does. So the gateway is created with a placeholder audience
    and patched right after.
    """
    stack = Stack.of(scope)

    function = _lambda.Function(
        scope, "GatewayAudienceUpdaterFn",
        runtime=LAMBDA_RUNTIME,
        handler="index.handler",
        code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_gateway_audience_updater")),
        timeout=Duration.minutes(2),
        memory_size=256,
    )

    function.add_to_role_policy(iam.PolicyStatement(
        actions=[
            "bedrock-agentcore-control:GetGateway",
            "bedrock-agentcore-control:UpdateGateway",
            "bedrock-agentcore:GetGateway",
            "bedrock-agentcore:UpdateGateway",
        ],
        # Gateways are created later, by the experiences: any gateway of this
        # account and Region, and nothing else.
        resources=[stack.format_arn(service="bedrock-agentcore", resource="gateway", resource_name="*")],
    ))

    function.add_to_role_policy(iam.PolicyStatement(
        actions=["iam:PassRole"],
        resources=[stack.format_arn(service="iam", region="", resource="role", resource_name="*")],
        conditions={
            "StringEquals": {
                "iam:PassedToService": "bedrock-agentcore.amazonaws.com",
            }
        },
    ))

    return cr.Provider(
        scope, "GatewayAudienceUpdaterProvider",
        on_event_handler=function,
    )


def register_lambda_tool(
        scope: Construct,
        instance: ConnectInstance,
        audience_updater: cr.Provider,
        tool: ConnectPatternProps.McpTool,
        name_prefix: str = "",
        name_suffix: str = "",
) -> RegisteredMcpTool:
    """The gateway and its application are called
    ``<name_prefix><function's construct ID><name_suffix>``. Both names have to
    be unique in the account: the prefix keeps two agents apart, the suffix
    two deployments."""
    name = f"{name_prefix}{tool.function.node.id}"
    unique_name = f"{name}{name_suffix}"
    target_name = tool.function.function_name

    gateway = agentcore.Gateway(
        scope, f"{name}Gateway",
        gateway_name=unique_name,
        authorizer_configuration=agentcore.GatewayAuthorizer.using_custom_jwt(
            discovery_url=f"https://{instance.instance_alias}.my.connect.aws/.well-known/openid-configuration",
            allowed_audience=["placeholder"],
        ),
    )

    depend_on_instance(instance, gateway)

    target = agentcore.GatewayTarget.for_lambda(
        scope, f"{name}GatewayTarget",
        gateway_target_name=target_name,
        gateway=gateway,
        lambda_function=tool.function,
        tool_schema=agentcore.ToolSchema.from_local_asset(str(tool.schema)),
    )

    audience_update = CustomResource(
        scope, f"{name}GatewayAudienceUpdate",
        service_token=audience_updater.service_token,
        properties={"GatewayId": gateway.gateway_id},
        resource_type="Custom::GatewayAudienceUpdate",
    )
    audience_update.node.add_dependency(gateway)

    mcp_app = appintegrations.CfnApplication(
        scope, f"{name}McpApp",
        name=unique_name,
        namespace=gateway.gateway_id,
        application_source_config=appintegrations.CfnApplication.ApplicationSourceConfigProperty(
            external_url_config=appintegrations.CfnApplication.ExternalUrlConfigProperty(
                access_url=gateway.gateway_url,
                approved_origins=[],
            )
        ),
        is_service=False,
        application_type="MCP_SERVER",
        tags=[
            CfnTag(key="AmazonConnectEnabled", value="true"),
        ],
    )
    mcp_app.node.add_dependency(audience_update)

    association = connect.CfnIntegrationAssociation(
        scope, f"{gateway.node.id}Association",
        instance_id=instance.attr_arn,
        integration_arn=mcp_app.attr_application_arn,
        integration_type="APPLICATION",
    )

    depend_on_instance(instance, association)
    association.node.add_dependency(mcp_app)

    return RegisteredMcpTool(
        tool_name=f"{target_name}___{tool.name}",
        function=tool.function,
        gateway=gateway,
        target=target,
        association=association,
        description=tool.definition["description"],
        input_schema=tool.definition["inputSchema"],
    )
