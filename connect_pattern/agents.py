"""Orchestration AI agents: prompt, tools and the security profile that lets
the agent use them.

An agent goes by three ARNs, and Connect tells them apart:

- ``…/<agent ID>:$LATEST`` is the agent as it was last saved. It is the ARN
  CloudFormation gives, and the one a contact flow names: a conversation runs
  the agent, and its prompt, as they were last saved. A change that is
  deployed reaches callers without anything being published again.
- ``…/<agent ID>:<number>`` is a published version. Every agent is published
  once, when it is created. The version number in an agent's trace is the
  number of the latest published version, whatever has been saved since.
- ``…/<agent ID>`` is the agent, whatever its version. It is where Connect
  looks for the agent's security profile when the agent calls a tool.
"""

from typing import List, Optional, Tuple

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

# Errors of a "disassociate" call that mean there was no association to remove.
_NOTHING_TO_UNDO = "InvalidParameterException|InvalidRequestException|ResourceNotFoundException"

# How the ARN CloudFormation gives for an agent ends.
_LAST_SAVED = ":$LATEST"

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
        name_suffix: str = "",
) -> Tuple[wisdom.CfnAIAgent, wisdom.CfnAIAgentVersion]:
    """Returns the agent and the version of it that is published when it is
    created. Calls run the agent as it was last saved.

    ``name_suffix`` is appended to the names of the prompt and of the agent,
    which have to be unique within the assistant."""
    tool_configurations = _return_to_control_tools()
    tool_configurations.extend(_mcp_tool(tool) for tool in mcp_tools)

    if kb_association:
        tool_configurations.append(_retrieve_tool(kb_association))

    prompt = wisdom.CfnAIPrompt(
        scope, f"{props.prompt.name}Prompt",
        assistant_id=assistant.attr_assistant_id,
        name=f"{props.prompt.name}{name_suffix}",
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
        name=f"{props.name}{name_suffix}",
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

    return agent, agent_version


def unqualified_arn(agent: wisdom.CfnAIAgent) -> str:
    """The ARN of an agent without ``:$LATEST`` at its end: the agent,
    whatever its version."""
    return Fn.select(0, Fn.split(_LAST_SAVED, agent.attr_ai_agent_arn))


def create_agent_security_profile(
        scope: Construct,
        instance: ConnectInstance,
        agent: wisdom.CfnAIAgent,
        mcp_tools: List[RegisteredMcpTool],
        name: str,
        name_suffix: str = "",
) -> connect.CfnSecurityProfile:
    """Create a security profile that allows the knowledge base search and the
    agent's MCP tools, and attach it to the agent.

    An AI agent can only call the tools its security profile allows. The
    profile is called ``<name>SP<name_suffix>``; profile names have to be
    unique within the instance.

    The profile is attached to the agent's ARN without a qualifier. Connect
    does not find a profile attached to ``…:$LATEST`` or to a version when
    the agent calls a tool, and the call fails with "Target entity not found".
    """
    security_profile = connect.CfnSecurityProfile(
        scope, f"{name}SecurityProfile",
        instance_arn=instance.attr_arn,
        security_profile_name=f"{name}SP{name_suffix}",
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
    entity_arn = unqualified_arn(agent)

    association_parameters = {
        "InstanceId": instance.attr_id,
        "EntityType": "AI_AGENT",
        "EntityArn": entity_arn,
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
        scope, f"{name}SecurityProfileBinding",
        install_latest_aws_sdk=True,
        on_create=associate,
        on_update=associate,
        on_delete=cr.AwsSdkCall(
            service="Connect",
            action="disassociateSecurityProfiles",
            parameters=association_parameters,
            # Nothing to undo when the profile was never associated, which is
            # the case when the association itself is what failed. Without
            # this, a failed deployment cannot roll back.
            ignore_error_codes_matching=_NOTHING_TO_UNDO,
        ),
        policy=cr.AwsCustomResourcePolicy.from_statements([
            iam.PolicyStatement(
                actions=[
                    "connect:AssociateSecurityProfiles",
                    "connect:DisassociateSecurityProfiles",
                ],
                # The agent under each of its ARNs: as it is, last saved, and published.
                resources=[
                    *instance_resources(instance),
                    entity_arn,
                    f"{entity_arn}:*",
                ],
            ),
            # Connect checks that the caller holds this permission, and it does
            # not accept a grant limited to the agent or its assistant ("Missing
            # wisdom:GetAiAgent permissions in credentials").
            iam.PolicyStatement(
                actions=["wisdom:GetAIAgent"],
                resources=["*"],
            ),
        ]),
    )

    association.node.add_dependency(agent)
    association.node.add_dependency(security_profile)

    return security_profile
