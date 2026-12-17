"""Orchestration AI agents: prompt, tools and the security profile that lets
the agent use them."""

from typing import List, Optional

from aws_cdk import (
    Fn,
    aws_connect as connect,
    aws_iam as iam,
    aws_wisdom as wisdom,
    custom_resources as cr,
)
from constructs import Construct

from .instance import ConnectInstance, depend_on_instance, instance_resources
from .mcp_tools import RegisteredMcpTool
from .props import ConnectPatternProps

# The two tools that end the agent's turn loop and give control back to the
# contact flow. The flow reads which one was used from the Lex session
# attribute "Tool" and either disconnects or transfers to the queue.
COMPLETE_TOOL = "COMPLETE"
ESCALATE_TOOL = "ESCALATE"


def _return_to_control_tools() -> List[wisdom.CfnAIAgent.ToolConfigurationProperty]:
    return [
        wisdom.CfnAIAgent.ToolConfigurationProperty(
            tool_name=COMPLETE_TOOL,
            tool_id=COMPLETE_TOOL,
            tool_type="RETURN_TO_CONTROL",
            description="End the conversation when the customer's issue has been resolved.",
            instruction=wisdom.CfnAIAgent.ToolInstructionProperty(
                instruction="Use this tool when the customer confirms their issue is resolved or has no further questions."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": "Brief summary of how the issue was resolved",
                    }
                },
            },
        ),
        wisdom.CfnAIAgent.ToolConfigurationProperty(
            tool_name=ESCALATE_TOOL,
            tool_id=ESCALATE_TOOL,
            tool_type="RETURN_TO_CONTROL",
            description="Transfer to a human agent when the issue cannot be resolved or the customer requests it.",
            instruction=wisdom.CfnAIAgent.ToolInstructionProperty(
                instruction="Use this tool when the customer is frustrated, requests a human agent, or the issue cannot be resolved autonomously."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "The reason for escalation",
                    }
                },
            },
        ),
    ]


def _mcp_tool(tool: RegisteredMcpTool) -> wisdom.CfnAIAgent.ToolConfigurationProperty:
    safe_name = Fn.join("_", Fn.split("-", tool.function.function_name))

    return wisdom.CfnAIAgent.ToolConfigurationProperty(
        tool_name=f"{safe_name}_",
        tool_type="MODEL_CONTEXT_PROTOCOL",
        tool_id=f"gateway_{tool.gateway.gateway_id}__{tool.tool_name}",
    )


def _retrieve_tool(
        kb_association: wisdom.CfnAssistantAssociation,
) -> wisdom.CfnAIAgent.ToolConfigurationProperty:
    """The built-in knowledge base search, bound to one knowledge base."""
    return wisdom.CfnAIAgent.ToolConfigurationProperty(
        tool_name="Retrieve",
        tool_type="MODEL_CONTEXT_PROTOCOL",
        tool_id="aws_service__qconnect_Retrieve",
        override_input_values=[
            wisdom.CfnAIAgent.ToolOverrideInputValueProperty(
                json_path="$.retrievalConfiguration.knowledgeSource.assistantAssociationIds",
                value=wisdom.CfnAIAgent.ToolOverrideInputValueConfigurationProperty(
                    constant=wisdom.CfnAIAgent.ToolOverrideConstantInputValueProperty(
                        type="JSON_STRING",
                        value=Fn.sub(
                            '["${AssocId}"]',
                            {"AssocId": kb_association.attr_assistant_association_id},
                        ),
                    )
                ),
            )
        ],
    )


def create_agent(
        scope: Construct,
        instance: ConnectInstance,
        assistant: wisdom.CfnAssistant,
        assistant_association: connect.CfnIntegrationAssociation,
        props: ConnectPatternProps.Agent,
        mcp_tools: List[RegisteredMcpTool],
        kb_association: Optional[wisdom.CfnAssistantAssociation] = None,
) -> wisdom.CfnAIAgent:
    tool_configurations = _return_to_control_tools()
    tool_configurations.extend(_mcp_tool(tool) for tool in mcp_tools)

    if kb_association:
        tool_configurations.append(_retrieve_tool(kb_association))

    prompt = wisdom.CfnAIPrompt(
        scope, f"{props.prompt.name}Prompt",
        assistant_id=assistant.attr_assistant_id,
        name=props.prompt.name,
        api_format=props.prompt.api_format,
        model_id=props.prompt.model_id,
        template_type=props.prompt.template_type,
        type=props.prompt.type,
        template_configuration=wisdom.CfnAIPrompt.AIPromptTemplateConfigurationProperty(
            text_full_ai_prompt_edit_template_configuration=wisdom.CfnAIPrompt.TextFullAIPromptEditTemplateConfigurationProperty(
                text=props.prompt.text,
            )
        ),
    )
    prompt.node.add_dependency(assistant_association)

    prompt_version = wisdom.CfnAIPromptVersion(
        scope, f"{props.prompt.name}Version",
        ai_prompt_id=prompt.attr_ai_prompt_id,
        assistant_id=assistant.attr_assistant_id,
    )
    prompt_version.node.add_dependency(prompt)

    agent = wisdom.CfnAIAgent(
        scope, f"{props.name}Agent",
        assistant_id=assistant.attr_assistant_id,
        name=props.name,
        type=props.type,
        configuration=wisdom.CfnAIAgent.AIAgentConfigurationProperty(
            orchestration_ai_agent_configuration=wisdom.CfnAIAgent.OrchestrationAIAgentConfigurationProperty(
                connect_instance_arn=instance.attr_arn,
                orchestration_ai_prompt_id=f"{prompt.attr_ai_prompt_id}:$LATEST",
                tool_configurations=tool_configurations,
            )
        ),
    )
    agent.node.add_dependency(prompt_version)

    if kb_association:
        agent.node.add_dependency(kb_association)

    # The agent can only reference tools of gateways the instance knows about.
    for tool in mcp_tools:
        agent.node.add_dependency(tool.association)

    agent_version = wisdom.CfnAIAgentVersion(
        scope, f"{props.name}Version",
        ai_agent_id=agent.attr_ai_agent_id,
        assistant_id=assistant.attr_assistant_id,
    )
    agent_version.node.add_dependency(agent)

    return agent


def create_agent_security_profile(
        scope: Construct,
        instance: ConnectInstance,
        agent: wisdom.CfnAIAgent,
        mcp_tools: List[RegisteredMcpTool],
) -> connect.CfnSecurityProfile:
    """Create a security profile that allows the knowledge base search and the
    agent's MCP tools, and attach it to the agent.

    An AI agent can only call the tools its security profile allows.
    """
    security_profile = connect.CfnSecurityProfile(
        scope, f"{agent.name}SecurityProfile",
        instance_arn=instance.attr_arn,
        security_profile_name=f"{agent.name}SP",
        permissions=["Wisdom.View"],
        applications=[
            connect.CfnSecurityProfile.ApplicationProperty(
                application_permissions=[tool.tool_name],
                namespace=tool.gateway.gateway_id,
                type="MCP",
            )
            for tool in mcp_tools
        ],
    )

    # The profile can only grant tools of gateways the instance knows about.
    for tool in mcp_tools:
        security_profile.node.add_dependency(tool.association)

    depend_on_instance(instance, security_profile)
    agent.node.add_dependency(security_profile)

    # CloudFormation cannot attach a security profile to an AI agent.
    security_profile_id = Fn.select(3, Fn.split("/", security_profile.attr_security_profile_arn))

    association_parameters = {
        "InstanceId": instance.attr_id,
        "EntityType": "AI_AGENT",
        "EntityArn": agent.attr_ai_agent_arn,
        "SecurityProfiles": [
            {"Id": security_profile_id},
        ],
    }

    associate = cr.AwsSdkCall(
        service="Connect",
        action="associateSecurityProfiles",
        parameters=association_parameters,
        physical_resource_id=cr.PhysicalResourceId.of("agent-sp-association"),
    )

    association = cr.AwsCustomResource(
        scope, f"{agent.name}SecurityProfileAssociation",
        install_latest_aws_sdk=True,
        on_create=associate,
        on_update=associate,
        on_delete=cr.AwsSdkCall(
            service="Connect",
            action="disassociateSecurityProfiles",
            parameters=association_parameters,
        ),
        policy=cr.AwsCustomResourcePolicy.from_statements([
            iam.PolicyStatement(
                actions=[
                    "connect:AssociateSecurityProfiles",
                    "connect:DisassociateSecurityProfiles",
                    "wisdom:GetAIAgent",
                ],
                resources=[
                    *instance_resources(instance),
                    agent.attr_assistant_arn,
                    agent.attr_ai_agent_arn,
                    f"{agent.attr_ai_agent_arn}:*",
                ],
            )
        ]),
    )

    association.node.add_dependency(agent)
    association.node.add_dependency(security_profile)

    return security_profile
