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

An agent can hand a conversation to another agent, which then talks to the
caller and uses its own tools until it gives the conversation back. Connect
asks four things of a hand-off, each of which it refuses or fails without:

- it names a published version of the other agent (``<agent ID>:<number>``),
  not the agent as last saved;
- the other agent has the reserved ``Complete`` tool, to give the
  conversation back with;
- the other agent's security profile is attached to the ARN of that version
  ("could not obtain an authorization token for the AI agent" otherwise);
- the security profiles of the agent that hands over allow the tools the
  other agent uses ("Tool is not allowed" otherwise).
"""

import re
from typing import List, Optional, Sequence, Tuple

from aws_cdk import (
    CustomResource,
    Duration,
    Fn,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_wisdom as wisdom,
    custom_resources as cr,
)
from constructs import Construct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .contact_flows import LAST_WORDS
from .instance import ConnectInstance, depend_on_instance, instance_resources
from .mcp_tools import RegisteredMcpTool
from .props import ConnectPatternProps, check_tool_inputs

# Errors of a "disassociate" call that mean there was no association to remove.
_NOTHING_TO_UNDO = "InvalidParameterException|InvalidRequestException|ResourceNotFoundException"

# How the ARN CloudFormation gives for an agent ends.
_LAST_SAVED = ":$LATEST"

# How many agents one agent can hand a conversation to (a Connect quota).
MAX_HANDOFFS = 5

# The two tools that end the agent's turn loop and give control back to the
# contact flow. The flow reads which one was used from the Lex session
# attribute "Tool" and either disconnects or transfers to the queue.
#
# The names are the ones Connect reserves. An agent can only be handed a
# conversation by another agent when its tool is called exactly "Complete":
# the hand-off to an agent that called it "COMPLETE" was refused ("must
# configure the reserved 'Complete' RETURN_TO_CONTROL tool").
COMPLETE_TOOL = "Complete"
ESCALATE_TOOL = "Escalate"

# An agent can have more tools that give the contact back to the flow: one for
# each experience it can transfer its caller to. The flow reads the tool that
# was used and sends the caller to the contact flow of that experience.
TRANSFER_TOOL_PREFIX = "TransferTo"


def transfer_tool_name(experience_name: str) -> str:
    """The name of the tool that transfers a caller to an experience. It is
    what the flow branches on, and it has to be a name a model accepts for a
    tool: letters and digits, 64 at most."""
    return (TRANSFER_TOOL_PREFIX + re.sub(r"[^A-Za-z0-9]", "", experience_name))[:64]


_SAID_FOR_YOU = (
    " One or two short sentences, in the language you speak with the customer. The contact center says them for you "
    "once you have used the tool, as the last thing the customer hears from you: write them as they are said, by the "
    "rules for spoken messages, and do not say them yourself as well"
)


def ending_inputs(reason: str, last_words: Optional[str] = None) -> dict:
    """What a tool that ends the agent's part of the conversation takes: a
    reason, which is what the call is remembered by and what an agent that
    handed the conversation over is told when it gets the conversation back.

    ``last_words`` is for an agent whose flow says its last words to the
    customer (``Experience.flow_says_last_words``): what those words are for
    this tool. The tool then takes them first, and they cannot be left out.
    An agent that says its last words itself has a tool that takes a reason
    and nothing else, as the agents AWS ships have."""
    properties = {"reason": {"type": "string", "description": reason}}

    if last_words:
        properties = {LAST_WORDS: {"type": "string", "description": last_words + "." + _SAID_FOR_YOU}, **properties}

    return {"type": "object", "properties": properties, "required": list(properties)}


_COMPLETION_LAST_WORDS = "Your goodbye to the customer"
_ESCALATION_LAST_WORDS = "What you tell the customer as you pass them to a person: that a person is taking over, and why"
_TRANSFER_LAST_WORDS = "What you tell the customer as you pass them on: which team is taking over"
_ESCALATION_REASON = "Why the customer needs a human agent, in one sentence"


def escalation_inputs(
        summary: Optional[ConnectPatternProps.EscalationSummary] = None, flow_says_last_words: bool = False,
) -> dict:
    """What the tool that passes a caller to a person takes: a reason, with
    a summary what the person who takes the call is told as well, and for an
    agent whose flow says its last words, those words. The flow finds each
    of them under its name in the Lex session attributes."""
    last_words = _ESCALATION_LAST_WORDS if flow_says_last_words else None

    if not summary:
        return ending_inputs(_ESCALATION_REASON, last_words)

    schema = ending_inputs(summary.in_language(_ESCALATION_REASON), last_words)
    schema["properties"].update(summary.tool_inputs)
    schema["required"] += list(summary.tool_inputs)
    check_tool_inputs(ESCALATE_TOOL, schema)

    return schema


def _return_to_control_tools(
        escalation_summary: Optional[ConnectPatternProps.EscalationSummary] = None, flow_says_last_words: bool = False,
) -> List[wisdom.CfnAIAgent.ToolConfigurationProperty]:
    """The two reserved tools, in the shape the agents AWS ships have them:
    a name, a type and a reason, and no tool ID. With an escalation summary
    the one that passes the caller to a person takes what that person is
    told, and for an agent whose flow says its last words each takes those."""
    return [
        wisdom.CfnAIAgent.ToolConfigurationProperty(
            tool_name=COMPLETE_TOOL,
            tool_type="RETURN_TO_CONTROL",
            description="End the conversation when the customer's issue has been resolved.",
            instruction=wisdom.CfnAIAgent.ToolInstructionProperty(
                instruction="Use this tool when the customer confirms their issue is resolved or has no further questions."
            ),
            input_schema=ending_inputs(
                "How the customer's issue was resolved, in one sentence", _COMPLETION_LAST_WORDS if flow_says_last_words else None,
            ),
        ),
        wisdom.CfnAIAgent.ToolConfigurationProperty(
            tool_name=ESCALATE_TOOL,
            tool_type="RETURN_TO_CONTROL",
            description="Transfer to a human agent when the issue cannot be resolved or the customer requests it.",
            instruction=wisdom.CfnAIAgent.ToolInstructionProperty(
                instruction="Use this tool when the customer is frustrated, requests a human agent, or the issue cannot be resolved autonomously."
            ),
            input_schema=escalation_inputs(escalation_summary, flow_says_last_words),
        ),
    ]


def _transfer_tool(experience_name: str, when: str, flow_says_last_words: bool = False) -> wisdom.CfnAIAgent.ToolConfigurationProperty:
    """A tool like the two reserved ones: using it ends the agent's part of
    the conversation and gives the contact back to the flow."""
    return wisdom.CfnAIAgent.ToolConfigurationProperty(
        tool_name=transfer_tool_name(experience_name),
        tool_type="RETURN_TO_CONTROL",
        description=f"Transfer the customer to {experience_name}.",
        instruction=wisdom.CfnAIAgent.ToolInstructionProperty(instruction=when),
        input_schema=ending_inputs("What the customer needs, in one sentence", _TRANSFER_LAST_WORDS if flow_says_last_words else None),
    )


def _mcp_tool(tool: RegisteredMcpTool) -> wisdom.CfnAIAgent.ToolConfigurationProperty:
    safe_name = Fn.join("_", Fn.split("-", tool.function.function_name))

    return wisdom.CfnAIAgent.ToolConfigurationProperty(
        tool_name=f"{safe_name}_",
        tool_type="MODEL_CONTEXT_PROTOCOL",
        tool_id=f"gateway_{tool.gateway.gateway_id}__{tool.tool_name}",
        # What the model is told the tool does and takes. Left out, Connect
        # copies both from the gateway when the agent is saved, and keeps the
        # copy: after the schema of a deployed tool changed, its agent went
        # on calling it with the old parameters, which the gateway refused
        # ("Missing required field(s)", seen in a deployment). Written here,
        # a change to the tool's schema is a change to the agent.
        description=tool.description,
        input_schema=tool.input_schema,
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
        transfers: Sequence[Tuple[str, str]] = (),
        escalation_summary: Optional[ConnectPatternProps.EscalationSummary] = None,
        flow_says_last_words: bool = False,
) -> Tuple[wisdom.CfnAIAgent, wisdom.CfnAIAgentVersion]:
    """Returns the agent and the version of it that is published when it is
    created. Calls run the agent as it was last saved.

    ``name_suffix`` is appended to the names of the prompt and of the agent,
    which have to be unique within the assistant.

    ``transfers`` are the experiences the agent can transfer its caller to:
    ``(name of the experience, when to transfer)`` of each. The agent gets
    one tool for each.

    With an ``escalation_summary``, the tool that passes the caller to a
    person asks the agent for what that person is told.

    With ``flow_says_last_words``, every tool that ends the agent's part of
    a call asks the agent for its last words to the customer: the flow says
    them (``contact_flows.say_last_words``). It is for an agent that can use
    a tool without a word."""
    tool_configurations = _return_to_control_tools(escalation_summary, flow_says_last_words)
    tool_configurations.extend(_transfer_tool(experience, when, flow_says_last_words) for experience, when in transfers)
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

    # The agent can only reference tools of gateways the instance knows about,
    # and a tool is in its gateway once the target is.
    for tool in mcp_tools:
        agent.node.add_dependency(tool.association)
        agent.node.add_dependency(tool.target)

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


def security_profile_id(security_profile: connect.CfnSecurityProfile) -> str:
    return Fn.select(3, Fn.split("/", security_profile.attr_security_profile_arn))


def create_agent_security_profile(
        scope: Construct,
        instance: ConnectInstance,
        agent: wisdom.CfnAIAgent,
        mcp_tools: List[RegisteredMcpTool],
        name: str,
        name_suffix: str = "",
) -> Tuple[connect.CfnSecurityProfile, cr.AwsCustomResource]:
    """Create a security profile that allows the knowledge base search and the
    agent's MCP tools, and attach it to the agent. Returns the profile and
    the resource that attaches it.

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
    entity_arn = unqualified_arn(agent)

    association_parameters = {
        "InstanceId": instance.attr_id,
        "EntityType": "AI_AGENT",
        "EntityArn": entity_arn,
        "SecurityProfiles": [
            {"Id": security_profile_id(security_profile)},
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

    return security_profile, association


# --- Hand-offs: one agent passes the conversation to another -------------------

def create_profile_binder(
        scope: Construct,
        instance: ConnectInstance,
        assistant: wisdom.CfnAssistant,
) -> cr.Provider:
    """Provider of the custom resource that attaches a security profile to an
    AI agent or to a published version of one, which a hand-off needs and
    CloudFormation cannot do. The version number is only known once the
    version is published, and it is a function that puts the ARN together."""
    function = _lambda.Function(
        scope, "ProfileBinderFn",
        runtime=LAMBDA_RUNTIME,
        architecture=_lambda.Architecture.ARM_64,
        handler="index.handler",
        code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_bind_agent_profile")),
        timeout=Duration.minutes(1),
    )

    function.add_to_role_policy(iam.PolicyStatement(
        actions=[
            "connect:AssociateSecurityProfiles",
            "connect:DisassociateSecurityProfiles",
            "connect:ListEntitySecurityProfiles",
        ],
        resources=[
            *instance_resources(instance),
            # Every agent of the assistant, under each of its ARNs.
            Stack.of(scope).format_arn(
                service="wisdom",
                resource="ai-agent",
                resource_name=f"{assistant.attr_assistant_id}/*",
            ),
        ],
    ))

    # Connect checks that the caller holds this permission, and it does not
    # accept a grant limited to the agent or its assistant ("Missing
    # wisdom:GetAiAgent permissions in credentials").
    function.add_to_role_policy(iam.PolicyStatement(
        actions=["wisdom:GetAIAgent"],
        resources=["*"],
    ))

    return cr.Provider(scope, "ProfileBinder", on_event_handler=function)


def bind_security_profile(
        scope: Construct,
        construct_id: str,
        binder: cr.Provider,
        instance: ConnectInstance,
        *,
        agent_arn: str,
        profile_id: str,
        version_number: Optional[str] = None,
) -> CustomResource:
    """Attach a security profile to an agent, or with ``version_number`` to
    that published version of it. ``agent_arn`` is the agent's ARN as
    CloudFormation gives it."""
    properties = {
        "InstanceId": instance.attr_id,
        "AgentArn": agent_arn,
        "SecurityProfileId": profile_id,
    }

    if version_number is not None:
        properties["VersionNumber"] = version_number

    binding = CustomResource(
        scope, construct_id,
        service_token=binder.service_token,
        resource_type="Custom::AgentSecurityProfile",
        properties=properties,
    )

    # The function, with its permissions, before anything is attached.
    binding.node.add_dependency(binder.on_event_handler)

    return binding


def publish_for_handoff(
        scope: Construct,
        binder: cr.Provider,
        instance: ConnectInstance,
        assistant: wisdom.CfnAssistant,
        *,
        name: str,
        agent: wisdom.CfnAIAgent,
        profile_id: str,
        fingerprint: str,
) -> str:
    """Publish a version of ``agent`` for a hand-off to name, and attach the
    agent's security profile to that version. Returns how the hand-off names
    it: ``<agent ID>:<version number>``.

    ``scope`` is the agent that hands over, which may be in another stack
    than ``agent``. The version belongs to the one that hands over: an agent
    does not know who hands conversations to it.

    ``fingerprint`` is part of the ID of the version, so that a change to
    ``agent`` publishes a new version when ``scope`` is deployed, and the
    hand-off follows it.
    """
    version = wisdom.CfnAIAgentVersion(
        scope, f"{name}Version{fingerprint}",
        ai_agent_id=agent.attr_ai_agent_id,
        assistant_id=assistant.attr_assistant_id,
    )

    binding = bind_security_profile(
        scope, f"{name}VersionProfile", binder, instance,
        agent_arn=agent.attr_ai_agent_arn,
        profile_id=profile_id,
        version_number=version.attr_version_number,
    )
    binding.node.add_dependency(version)

    return binding.get_att_string("AgentVersion")


def set_handoffs(agent: wisdom.CfnAIAgent, handoffs: Sequence[Tuple[str, str]]) -> None:
    """Tell ``agent`` which agents it can hand the conversation to:
    ``(<agent ID>:<version number>, when to hand over)`` of each.

    The other agent then talks to the caller until it uses its ``Complete``
    or ``Escalate`` tool, which gives the conversation back to ``agent``
    together with the reason.
    """
    # Written as an override: the property is not in every version of the
    # CDK this construct works with.
    agent.add_property_override(
        "Configuration.OrchestrationAIAgentConfiguration.MultiAgentConfigurations",
        [
            {
                "HandoffAgentConfiguration": {
                    "AgentTarget": {"AIAgentId": agent_version},
                    "Instruction": {"Instruction": when},
                    # The value the hand-offs that were tried had.
                    "ImmediateHandoff": False,
                },
            }
            for agent_version, when in handoffs
        ],
    )
