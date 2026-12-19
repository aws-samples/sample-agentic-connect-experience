"""Synth tests of the constructs and of the sample app. Nothing is deployed."""

import json
import re

import aws_cdk as cdk
import pytest
from aws_cdk import aws_bedrockagentcore as agentcore, aws_lambda as _lambda, aws_s3 as s3
from aws_cdk.assertions import Template

from conftest import ENV, REPO_ROOT
from connect_pattern import (
    Handoff,
    DEFAULT_LANG_DEFINITION,
    ConnectPattern,
    ConnectPatternProps,
    Experience,
    KnowledgeBase,
    OutboundCaller,
    TurnTaking,
    VoiceProfile,
)
from connect_pattern.contact_flows import AGENTIC_VOICE_FLOW_PATH, render_flow_template
from connect_pattern.prompts import voice_agent_prompt
from stacks import ChargerDoctorStack, CustomerSupportStack, FrontDoorStack, SharedStack, TechnicianVisitStack

PROMPT = voice_agent_prompt(role="You take orders for a pizzeria.", instructions=["Ask what the customer wants."])
LANGUAGES = DEFAULT_LANG_DEFINITION


# --- Helpers ----------------------------------------------------------------------

def _props(**overrides) -> ConnectPatternProps:
    props = dict(
        country_code_detection_fallback="+1",
        instance=ConnectPatternProps.Instance(alias="my-contact-center"),
        lex_bot=ConnectPatternProps.LexBot(name="MyBot", locales=["en_US", "es_ES"]),
        phone_number=ConnectPatternProps.PhoneNumber(country_code="US"),
        escalation_queue=ConnectPatternProps.EscalationQueue(time_zone="America/New_York"),
    )
    props.update(overrides)

    return ConnectPatternProps(**props)


def _pattern(app, **overrides):
    """A pattern in a stack of its own."""
    stack = cdk.Stack(app, "Shared", env=ENV)

    return stack, ConnectPattern(stack, "ConnectPattern", _props(**overrides))


def _experience(scope, pattern, construct_id="Orders", **overrides) -> Experience:
    arguments = dict(pattern=pattern, prompt=PROMPT, languages=LANGUAGES, time_zone="America/New_York")
    arguments.update(overrides)

    return Experience(scope, construct_id, **arguments)


def _tool(scope, name="PLACE_ORDER") -> ConnectPatternProps.McpTool:
    function = _lambda.Function(
        scope, "Function",
        runtime=_lambda.Runtime.PYTHON_3_14,
        handler="index.handler",
        code=_lambda.Code.from_inline("def handler(event, context): return {}"),
    )

    return ConnectPatternProps.McpTool(
        name=name,
        function=function,
        schema=agentcore.ToolSchema.from_inline([
            agentcore.ToolDefinition(
                name=name,
                description="Places the order.",
                input_schema=agentcore.SchemaDefinition(type=agentcore.SchemaDefinitionType.OBJECT),
            )
        ]),
    )


def _flow(template: Template, name: str) -> dict:
    """The content of a contact flow as a dict, references replaced by text."""
    (flow,) = template.find_resources("AWS::Connect::ContactFlow", {"Properties": {"Name": name}}).values()
    content = flow["Properties"]["Content"]

    if isinstance(content, dict):
        content = "".join(part if isinstance(part, str) else "REFERENCE" for part in content["Fn::Join"][1])

    return json.loads(content)


def _action(flow: dict, action_type: str, identifier: str = None) -> dict:
    (action,) = [
        a for a in flow["Actions"]
        if a["Type"] == action_type and identifier in (None, a["Identifier"])
    ]

    return action


def _action_by_id(flow: dict, identifier: str) -> dict:
    (action,) = [a for a in flow["Actions"] if a["Identifier"] == identifier]

    return action


def _count(template: Template, **expected) -> None:
    for resource_type, count in expected.items():
        template.resource_count_is("AWS::" + resource_type.replace("__", "::"), count)


def _flow_types(template: Template) -> list:
    """The type of every contact flow of a stack. An experience has one
    ``CONTACT_FLOW``; the pattern has the ``CUSTOMER_QUEUE`` flow callers wait in."""
    return sorted(
        flow["Properties"]["Type"] for flow in template.find_resources("AWS::Connect::ContactFlow").values()
    )


# --- ConnectPattern: what is shared -----------------------------------------------------

def test_pattern_creates_what_is_shared_and_no_experience(app):
    stack, pattern = _pattern(app)
    template = Template.from_stack(stack)

    _count(
        template,
        Connect__Instance=1, Connect__PhoneNumber=1, Connect__Queue=1, CustomerProfiles__Domain=1,
        Wisdom__Assistant=1, Lex__Bot=1, Lex__BotAlias=1,
        Wisdom__AIAgent=0, Connect__DataTable=0,
    )

    assert pattern.experiences == {}
    assert _flow_types(template) == ["CUSTOMER_QUEUE"]
    template.has_resource_properties("AWS::Wisdom::Assistant", {"Name": "my-contact-center-assistant"})


def test_only_what_the_props_ask_for_is_created(app):
    stack, pattern = _pattern(app, phone_number=None, escalation_queue=None)

    assert pattern.phone_number is None and pattern.escalation_queue is None
    assert pattern.escalation_hold_flow is None
    template = Template.from_stack(stack)

    _count(template, Connect__PhoneNumber=0, Connect__Queue=0, Connect__ContactFlow=0)
    # Nothing of the instance has to be looked up either.
    assert not template.find_resources("Custom::ConnectPrompt")
    assert not template.find_resources("Custom::ConnectProfile")


def test_existing_instance_is_not_created_again(app):
    arn = "arn:aws:connect:us-east-1:111122223333:instance/0f0f0f0f-1111-2222-3333-444444444444"
    stack, pattern = _pattern(app, instance=ConnectPatternProps.Instance(alias="existing", arn=arn))

    assert pattern.instance.attr_id == "0f0f0f0f-1111-2222-3333-444444444444"
    _count(Template.from_stack(stack), Connect__Instance=0)


def test_customer_profiles_domain_is_linked_to_the_instance(app):
    stack, _ = _pattern(app)

    Template.from_stack(stack).has_resource_properties("AWS::CustomerProfiles::Integration", {
        "DomainName": "amazon-connect-my-contact-center-domain",
        "ObjectTypeName": "CTR",
    })


def test_escalation_queue_comes_with_a_routing_profile_that_serves_it(app):
    stack, pattern = _pattern(app)
    queue = cdk.Stack.of(pattern).resolve(pattern.escalation_queue.attr_queue_arn)

    Template.from_stack(stack).has_resource_properties("AWS::Connect::RoutingProfile", {
        "DefaultOutboundQueueArn": queue,
        "QueueConfigs": [{"Delay": 0, "Priority": 1, "QueueReference": {"Channel": "VOICE", "QueueArn": queue}}],
    })


def _admin_user(app, **overrides):
    stack, pattern = _pattern(
        app,
        admin_user=ConnectPatternProps.AdminUser(password=cdk.SecretValue.unsafe_plain_text("Passw0rd-for-tests")),
        **overrides,
    )

    template = Template.from_stack(stack)
    (user,) = template.find_resources("AWS::Connect::User").values()
    lookups = [
        (resource["Properties"]["Kind"], resource["Properties"]["Name"])
        for resource in template.find_resources("Custom::ConnectProfile").values()
    ]

    return pattern, user["Properties"], lookups


def test_admin_password_is_asked_for_at_deploy_time_when_none_is_given(app):
    stack, _ = _pattern(app, admin_user=ConnectPatternProps.AdminUser())
    template = Template.from_stack(stack)

    parameter = template.to_json()["Parameters"]["ConnectAdminPassword"]
    (user,) = template.find_resources("AWS::Connect::User").values()

    assert parameter["NoEcho"] is True
    assert parameter["AllowedPattern"] == r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)\S{8,64}$"
    assert user["Properties"]["Password"] == {"Ref": "ConnectAdminPassword"}
    assert user["Properties"]["Username"] == "admin"


def test_no_password_parameter_when_a_password_is_given(app):
    stack, _ = _pattern(
        app,
        admin_user=ConnectPatternProps.AdminUser(password=cdk.SecretValue.unsafe_plain_text("Passw0rd-for-tests")),
    )

    assert "ConnectAdminPassword" not in Template.from_stack(stack).to_json().get("Parameters", {})


def test_admin_user_takes_the_escalated_contacts(app):
    pattern, user, lookups = _admin_user(app)
    stack = cdk.Stack.of(pattern)

    assert user["Username"] == "admin"
    assert user["Password"] == "Passw0rd-for-tests"
    assert user["RoutingProfileArn"] == stack.resolve(pattern.escalation_routing_profile.attr_routing_profile_arn)

    # Only the built-in Admin security profile has to be looked up.
    assert lookups == [("SecurityProfile", "Admin")]


def test_escalated_callers_wait_with_audio_and_no_spoken_message(app):
    """A queued contact otherwise runs the queue flow the instance comes with,
    which speaks English to a caller of any language."""
    stack, pattern = _pattern(app)
    template = Template.from_stack(stack)

    (lookup,) = template.find_resources("Custom::ConnectPrompt").values()
    assert lookup["Properties"]["Kind"] == "Prompt"
    # The music the queue flow of a new instance plays.
    assert lookup["Properties"]["Name"] == "Music_Pop_ThisAndThatIsLife_Inst.wav"

    template.has_resource_properties("AWS::Connect::ContactFlow", {"Name": "Escalation queue hold", "Type": "CUSTOMER_QUEUE"})
    flow = _flow(template, "Escalation queue hold")

    assert "${" not in json.dumps(flow)
    assert flow["Metadata"]["name"] == "Escalation queue hold"

    # One block, as in the queue flow an instance is created with.
    (loop,) = flow["Actions"]

    assert loop["Type"] == "MessageParticipantIteratively"
    assert flow["StartAction"] == loop["Identifier"]
    # The prompt that was looked up, and nothing that is said.
    assert loop["Parameters"] == {"Messages": [{"PromptId": "REFERENCE"}]}
    assert loop["Transitions"] == {"Errors": [], "Conditions": []}


def test_the_audio_callers_wait_with_can_be_chosen(app):
    stack, _ = _pattern(
        app,
        escalation_queue=ConnectPatternProps.EscalationQueue(
            time_zone="America/New_York", name="People", hold_prompt="Music_Jazz_MyTimetoFly_Inst.wav",
        ),
    )
    template = Template.from_stack(stack)

    (lookup,) = template.find_resources("Custom::ConnectPrompt").values()

    assert lookup["Properties"]["Name"] == "Music_Jazz_MyTimetoFly_Inst.wav"
    template.has_resource_properties("AWS::Connect::ContactFlow", {"Name": "People hold"})


def test_profile_finder_may_only_list_the_profiles_of_the_instance(app):
    stack, pattern = _pattern(app, admin_user=ConnectPatternProps.AdminUser())
    instance_arn = cdk.Stack.of(pattern).resolve(pattern.instance.attr_arn)

    statements = [
        statement
        for policy in Template.from_stack(stack).find_resources("AWS::IAM::Policy").values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if "connect:ListSecurityProfiles" in statement["Action"]
    ]

    assert len(statements) == 1
    assert statements[0]["Action"] == [
        "connect:ListSecurityProfiles", "connect:ListRoutingProfiles", "connect:ListPrompts",
    ]
    assert statements[0]["Resource"] == [instance_arn, {"Fn::Join": ["", [instance_arn, "/*"]]}]


def test_admin_user_gets_the_basic_routing_profile_without_an_escalation_queue(app):
    pattern, _, lookups = _admin_user(app, escalation_queue=None)

    assert pattern.escalation_routing_profile is None
    assert sorted(lookups) == [("RoutingProfile", "Basic Routing Profile"), ("SecurityProfile", "Admin")]


def test_bot_runs_with_a_role_that_can_reach_the_assistant(app):
    """The account-wide service-linked role only reaches a new assistant after
    a manual step in the Connect console; the bot's own role needs none."""
    stack, pattern = _pattern(app)
    template = Template.from_stack(stack)
    resolve = cdk.Stack.of(pattern).resolve

    (bot,) = template.find_resources("AWS::Lex::Bot").values()
    role_id = bot["Properties"]["RoleArn"]["Fn::GetAtt"][0]
    role = template.to_json()["Resources"][role_id]

    assert role["Type"] == "AWS::IAM::Role"
    assert role["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] == {
        "Service": "lexv2.amazonaws.com",
    }

    statements = {
        statement["Sid"]: statement
        for policy in template.find_resources("AWS::IAM::Policy").values()
        if {"Ref": role_id} in policy["Properties"]["Roles"]
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
    }

    assistant_arn = resolve(pattern.assistant.attr_assistant_arn)

    assert statements["QInConnectAssistantPolicy"]["Action"] == ["wisdom:CreateSession", "wisdom:GetAssistant"]
    assert statements["QInConnectAssistantPolicy"]["Resource"] == [assistant_arn, {"Fn::Join": ["", [assistant_arn, "/*"]]}]
    assert statements["QInConnectSessionsPolicy"]["Action"] == ["wisdom:SendMessage", "wisdom:GetNextMessage"]
    assert ":session/" in json.dumps(statements["QInConnectSessionsPolicy"]["Resource"])
    assert "aws-service-role" not in json.dumps(bot["Properties"])


def test_a_new_bot_role_reaches_the_alias_that_answers_calls(app):
    """A published bot version keeps the role it was created with. A change of
    role must therefore rebuild the bot and publish a new version, or calls
    keep running with the old role."""
    stack, _ = _pattern(app)
    template = Template.from_stack(stack)

    (bot,) = template.find_resources("AWS::Lex::Bot").values()
    role_id = bot["Properties"]["RoleArn"]["Fn::GetAtt"][0]

    # A change of description makes CloudFormation publish a new version, and it names the role.
    (version,) = template.find_resources("AWS::Lex::BotVersion").values()
    assert {"Ref": role_id} in version["Properties"]["Description"]["Fn::Join"][1]

    # The locales are built again first: the custom resource runs when the role changes.
    (build,) = [
        resource["Properties"]
        for resource in template.find_resources("AWS::CloudFormation::CustomResource").values()
        if "ConfigHash" in resource["Properties"]
    ]
    assert build["RoleArn"] == {"Fn::GetAtt": [role_id, "Arn"]}

    # And the alias follows the version.
    (alias,) = template.find_resources("AWS::Lex::BotAlias").values()
    assert "BotVersion" in json.dumps(alias["Properties"]["BotVersion"])


def test_bot_and_alias_carry_the_tag_connect_looks_for(app):
    stack, _ = _pattern(app)
    template = Template.from_stack(stack)
    tag = {"Key": "AmazonConnectEnabled", "Value": "True"}

    (bot,) = template.find_resources("AWS::Lex::Bot").values()
    (alias,) = template.find_resources("AWS::Lex::BotAlias").values()

    assert tag in bot["Properties"]["BotTags"]
    assert tag in alias["Properties"]["BotAliasTags"]


# What "<alias>-<start of the unique part of the stack ID>" looks like in a template.
def _alias_with_suffix(alias: str, stack_id: dict) -> dict:
    unique_part = {"Fn::Select": [2, {"Fn::Split": ["/", stack_id]}]}

    return {"Fn::Join": ["", [f"{alias}-", {"Fn::Select": [0, {"Fn::Split": ["-", unique_part]}]}]]}


def test_unique_alias_suffix_comes_from_the_stack_id(app):
    stack, pattern = _pattern(
        app, instance=ConnectPatternProps.Instance(alias="my-contact-center", unique_alias_suffix=True),
    )

    Template.from_stack(stack).has_resource_properties("AWS::Connect::Instance", {
        "InstanceAlias": _alias_with_suffix("my-contact-center", {"Ref": "AWS::StackId"}),
    })


def test_alias_is_exact_without_the_unique_suffix(app):
    stack, _ = _pattern(app)

    Template.from_stack(stack).has_resource_properties("AWS::Connect::Instance", {
        "InstanceAlias": "my-contact-center",
    })


def test_experience_in_another_stack_uses_the_alias_of_the_patterns_stack(app):
    shared, pattern = _pattern(
        app, instance=ConnectPatternProps.Instance(alias="my-contact-center", unique_alias_suffix=True),
    )
    orders = cdk.Stack(app, "Orders", env=ENV)
    _experience(orders, pattern, tools=[_tool(orders)])

    (gateway,) = Template.from_stack(orders).find_resources("AWS::BedrockAgentCore::Gateway").values()
    discovery_url = json.dumps(gateway["Properties"]["AuthorizerConfiguration"]["CustomJWTAuthorizer"]["DiscoveryUrl"])

    # The ID of the pattern's stack, imported, and not the ID of the experience's own stack.
    assert "Fn::ImportValue" in discovery_url and "Shared:" in discovery_url
    assert '{"Ref": "AWS::StackId"}' not in discovery_url


def test_unique_alias_suffix_needs_an_instance_the_pattern_creates():
    with pytest.raises(ValueError, match="existing instance"):
        ConnectPatternProps.Instance(alias="existing", arn="arn:aws:connect:us-east-1:1:instance/x", unique_alias_suffix=True)

    with pytest.raises(ValueError, match="53 characters"):
        ConnectPatternProps.Instance(alias="a" * 54, unique_alias_suffix=True)


def test_props_reject_an_unknown_voice_provider():
    with pytest.raises(ValueError, match="voice_provider"):
        _props(voice_provider="acme")


# --- Experience ----------------------------------------------------------------------------

def test_experience_bundles_agent_language_table_and_flow(app):
    stack, pattern = _pattern(app)
    experience = _experience(stack, pattern, tools=[_tool(stack)])
    template = Template.from_stack(stack)

    assert experience.name == "Orders"
    assert pattern.experiences == {"Orders": experience}

    template.has_resource_properties("AWS::Wisdom::AIAgent", {"Name": _in_this_deployment("OrdersAgent")})
    template.has_resource_properties("AWS::Wisdom::AIPrompt", {"Name": _in_this_deployment("OrdersPrompt")})
    template.has_resource_properties("AWS::Connect::DataTable", {"Name": "OrdersDataTable"})
    template.has_resource_properties(
        "AWS::Connect::SecurityProfile", {"SecurityProfileName": _in_this_deployment("OrdersAgentSP")},
    )
    _count(template, BedrockAgentCore__Gateway=1, Connect__DataTableRecord=1)
    assert _flow_types(template) == ["CONTACT_FLOW", "CUSTOMER_QUEUE"]


def _as_cloudformation_resolves(expression, attributes: dict):
    """What CloudFormation makes of an expression at deployment, given the
    value of every attribute it reads (by the name of the attribute)."""
    resolve = lambda value: _as_cloudformation_resolves(value, attributes)

    if isinstance(expression, list):
        return [resolve(item) for item in expression]

    if not isinstance(expression, dict):
        return expression

    if len(expression) == 1:
        (function, argument), = expression.items()

        if function == "Fn::GetAtt":
            return attributes[argument[1]]

        if function == "Fn::Join":
            return argument[0].join(resolve(argument[1]))

        if function == "Fn::Split":
            return resolve(argument[1]).split(argument[0])

        if function == "Fn::Select":
            return resolve(argument[1])[argument[0]]

    return {key: resolve(value) for key, value in expression.items()}


# As the service gives them (seen in an account): the ARN of an agent ends in ":$LATEST".
_AGENT = "arn:aws:wisdom:us-east-1:111122223333:ai-agent/22222222-2222-2222-2222-222222222222/55555555-5555-5555-5555-555555555555"
_INSTANCE = "arn:aws:connect:us-east-1:111122223333:instance/11111111-1111-1111-1111-111111111111"
_DEPLOYED = {
    "Id": "11111111-1111-1111-1111-111111111111",
    "Arn": _INSTANCE,
    "SecurityProfileArn": f"{_INSTANCE}/security-profile/88888888-8888-8888-8888-888888888888",
}


@pytest.mark.parametrize("agent_arn", [f"{_AGENT}:$LATEST", _AGENT], ids=["ends in $LATEST", "has no qualifier"])
def test_the_security_profile_is_attached_to_the_agent_whatever_its_version(app, agent_arn):
    """Connect looks for the security profile of an agent under the agent's ARN
    without a qualifier. A profile attached to "…:$LATEST", the ARN
    CloudFormation gives, or to a version is not found when the agent calls a
    tool: the call fails with "Target entity not found" (seen in an account,
    where only agents with the profile on the ARN without a qualifier could
    search the knowledge base)."""
    stack, pattern = _pattern(app)
    _experience(stack, pattern)
    template = Template.from_stack(stack)

    (agent,) = template.find_resources("AWS::Wisdom::AIAgent")
    (profile,) = template.find_resources("AWS::Connect::SecurityProfile")
    (association,) = template.find_resources("Custom::AWS").values()

    assert {agent, profile} <= set(association["DependsOn"])

    deployed = {**_DEPLOYED, "AIAgentArn": agent_arn}
    calls = {
        event: json.loads(_as_cloudformation_resolves(association["Properties"][event], deployed))
        for event in ("Create", "Update", "Delete")
    }
    the_pair = {
        "InstanceId": "11111111-1111-1111-1111-111111111111",
        "EntityType": "AI_AGENT",
        "EntityArn": _AGENT,
        "SecurityProfiles": [{"Id": "88888888-8888-8888-8888-888888888888"}],
    }

    assert {event: (call["service"], call["action"]) for event, call in calls.items()} == {
        "Create": ("Connect", "associateSecurityProfiles"),
        "Update": ("Connect", "associateSecurityProfiles"),
        "Delete": ("Connect", "disassociateSecurityProfiles"),
    }
    assert [call["parameters"] for call in calls.values()] == [the_pair] * 3

    # The custom resource may do so: on the instance and on the agent under each of its ARNs.
    (policy,) = [
        resource for name, resource in template.find_resources("AWS::IAM::Policy").items()
        if "SecurityProfileBinding" in name
    ]
    statement, read_agent = _as_cloudformation_resolves(policy["Properties"]["PolicyDocument"]["Statement"], deployed)

    assert statement["Action"] == ["connect:AssociateSecurityProfiles", "connect:DisassociateSecurityProfiles"]
    assert sorted(statement["Resource"]) == sorted([_INSTANCE, f"{_INSTANCE}/*", _AGENT, f"{_AGENT}:*"])
    assert read_agent == {"Action": "wisdom:GetAIAgent", "Effect": "Allow", "Resource": "*"}


def test_the_contact_flow_names_the_agent_as_cloudformation_gives_it(app):
    """The flow hands "…:$LATEST" to Connect, which then runs the agent and
    its prompt as they were last saved (seen in an account: a prompt changed
    by a deployment answered the next conversation, with nothing published
    again). Only the security profile goes on the ARN without a qualifier."""
    stack, pattern = _pattern(app)
    _experience(stack, pattern)
    template = Template.from_stack(stack)

    (agent,) = template.find_resources("AWS::Wisdom::AIAgent")
    (flow,) = [
        resource for resource in template.find_resources("AWS::Connect::ContactFlow").values()
        if resource["Properties"]["Type"] == "CONTACT_FLOW"
    ]
    content = json.dumps(flow["Properties"]["Content"])

    assert json.dumps({"Fn::GetAtt": [agent, "AIAgentArn"]}) in content
    assert "$LATEST" not in content


def test_every_agent_is_published_once(app):
    """Once, when it is created, as the original constructs did. Calls run
    the agent as it was last saved, so a later change needs no new version;
    whether an agent can take calls with no version at all has not been tried."""
    stack, pattern = _pattern(app)
    _experience(stack, pattern)
    template = Template.from_stack(stack)

    (agent,) = template.find_resources("AWS::Wisdom::AIAgent")
    (version,) = template.find_resources("AWS::Wisdom::AIAgentVersion").values()

    assert version["Properties"]["AIAgentId"] == {"Fn::GetAtt": [agent, "AIAgentId"]}


def _in_this_deployment(name: str) -> dict:
    """``<name>-<8 characters of the ID of the stack the resource is in>``."""
    return _alias_with_suffix(name, {"Ref": "AWS::StackId"})


def test_names_that_must_be_unique_are_new_with_every_deployment_of_the_experience(app):
    """An experience can be destroyed and deployed again, even when a failed
    deployment left a resource behind under the old name."""
    shared, pattern = _pattern(app)
    orders = cdk.Stack(app, "Orders", env=ENV)
    _experience(orders, pattern, tools=[_tool(orders)])
    template = Template.from_stack(orders)

    for resource_type, name_property, name in [
        ("AWS::Wisdom::AIPrompt", "Name", "OrdersPrompt"),
        ("AWS::Wisdom::AIAgent", "Name", "OrdersAgent"),
        ("AWS::Connect::SecurityProfile", "SecurityProfileName", "OrdersAgentSP"),
        ("AWS::BedrockAgentCore::Gateway", "Name", "OrdersFunction"),
        ("AWS::AppIntegrations::Application", "Name", "OrdersFunction"),
    ]:
        # The ID of the experience's own stack, not of the pattern's.
        template.has_resource_properties(resource_type, {name_property: _in_this_deployment(name)})

    # What callers and the outbound caller refer to keeps its plain name.
    template.has_resource_properties("AWS::Connect::ContactFlow", {"Name": "Orders"})
    template.has_resource_properties("AWS::Connect::DataTable", {"Name": "OrdersDataTable"})


def test_experience_in_its_own_stack_only_reads_from_the_pattern(app):
    shared, pattern = _pattern(app)
    orders = cdk.Stack(app, "Orders", env=ENV)
    _experience(orders, pattern, tools=[_tool(orders)])

    assembly = app.synth()
    shared_template = Template.from_stack(shared)
    orders_template = Template.from_stack(orders)

    # Everything the experience owns is in its stack, nothing in the shared one.
    _count(shared_template, Wisdom__AIAgent=0, Connect__DataTable=0, BedrockAgentCore__Gateway=0)
    assert _flow_types(shared_template) == ["CUSTOMER_QUEUE"]
    _count(orders_template, Wisdom__AIAgent=1, Connect__ContactFlow=1, Connect__DataTable=1, BedrockAgentCore__Gateway=1,
           Connect__Instance=0, Lex__Bot=0)

    # The dependency goes one way.
    dependencies = {
        stack.stack_name: [dependency.id for dependency in stack.dependencies if not dependency.id.endswith(".assets")]
        for stack in assembly.stacks
    }

    assert dependencies == {"Shared": [], "Orders": ["Shared"]}


def test_experience_agent_gets_the_tools_and_knowledge_base_it_was_given(app):
    stack, pattern = _pattern(app)
    articles = KnowledgeBase(stack, "Articles", pattern=pattern, bucket=s3.Bucket(stack, "Docs"))
    _experience(stack, pattern, tools=[_tool(stack)], knowledge_base=articles)

    (agent,) = Template.from_stack(stack).find_resources("AWS::Wisdom::AIAgent").values()
    tools = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["ToolConfigurations"]

    assert [tool["ToolType"] for tool in tools] == [
        "RETURN_TO_CONTROL", "RETURN_TO_CONTROL", "MODEL_CONTEXT_PROTOCOL", "MODEL_CONTEXT_PROTOCOL",
    ]
    assert [tool["ToolName"] for tool in tools[:2]] == ["Complete", "Escalate"]
    assert tools[-1]["ToolId"] == "aws_service__qconnect_Retrieve"


def test_the_two_tools_that_give_the_contact_back_are_the_ones_connect_reserves(app):
    """Connect recognises them by their exact names. Seen in an account: an
    agent whose tool was called "COMPLETE" could not be handed a conversation
    ("must configure the reserved 'Complete' RETURN_TO_CONTROL tool"), and
    agents with the two tools in this shape, which is the one the agents AWS
    ships have, could: a name, a type, one reason, and no tool ID."""
    stack, pattern = _pattern(app)
    _experience(stack, pattern)

    (agent,) = Template.from_stack(stack).find_resources("AWS::Wisdom::AIAgent").values()
    complete, escalate = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["ToolConfigurations"]

    for tool, name in ((complete, "Complete"), (escalate, "Escalate")):
        assert set(tool) == {"ToolName", "ToolType", "Description", "Instruction", "InputSchema"}
        assert (tool["ToolName"], tool["ToolType"]) == (name, "RETURN_TO_CONTROL")
        assert set(tool["InputSchema"]["properties"]) == {"reason"} and tool["InputSchema"]["required"] == ["reason"]
        assert tool["Instruction"]["Instruction"].startswith("Use this tool when ")


def test_the_flow_branches_on_the_names_of_those_two_tools(orders_flow):
    """The name of the tool the agent used is what the flow finds in the Lex
    session attribute "Tool"."""
    tool_used = _action(orders_flow, "Compare", "Check contact attributes")

    assert tool_used["Parameters"] == {"ComparisonValue": "$.Lex.SessionAttributes.Tool"}
    assert {
        branch["Condition"]["Operands"][0]: _action_by_id(orders_flow, branch["NextAction"])["Type"]
        for branch in tool_used["Transitions"]["Conditions"]
    } == {"Complete": "DisconnectParticipant", "Escalate": "UpdateContactEventHooks"}

    # What the flow designer shows is what the flow does.
    shown = orders_flow["Metadata"]["ActionMetadata"][tool_used["Identifier"]]["conditionMetadata"]
    assert [condition["value"] for condition in shown] == ["Complete", "Escalate"]


def test_a_deployed_knowledge_base_is_left_as_it_was_created(app):
    """A change to the knowledge base makes CloudFormation update its
    association too, and that update is not supported: the deployment rolls
    back (seen when a tag was added to the knowledge base). A change to the
    assistant or to the association replaces it. So what these three are
    created with is written down here, and changing it is a decision."""
    stack, pattern = _pattern(app)
    KnowledgeBase(stack, "Articles", pattern=pattern, bucket=s3.Bucket(stack, "Docs"))
    template = Template.from_stack(stack)
    resources = template.to_json()["Resources"]

    def only(resource_type):
        ((logical_id, resource),) = template.find_resources(resource_type).items()

        return logical_id, resource["Properties"]

    assistant, assistant_properties = only("AWS::Wisdom::Assistant")
    knowledge_base, knowledge_base_properties = only("AWS::Wisdom::KnowledgeBase")
    _, association_properties = only("AWS::Wisdom::AssistantAssociation")
    (key,) = [i for i, r in resources.items() if r["Type"] == "AWS::KMS::Key" and "Articles" in i]
    (integration,) = template.find_resources("AWS::AppIntegrations::DataIntegration")

    assert assistant_properties == {"Name": "my-contact-center-assistant", "Type": "AGENT"}
    assert knowledge_base_properties == {
        "Name": "Articles",
        "KnowledgeBaseType": "EXTERNAL",
        "ServerSideEncryptionConfiguration": {"KmsKeyId": {"Fn::GetAtt": [key, "Arn"]}},
        "SourceConfiguration": {
            "AppIntegrations": {"AppIntegrationArn": {"Fn::GetAtt": [integration, "DataIntegrationArn"]}},
        },
    }
    assert association_properties == {
        "AssistantId": {"Fn::GetAtt": [assistant, "AssistantId"]},
        "AssociationType": "KNOWLEDGE_BASE",
        "Association": {"KnowledgeBaseId": {"Fn::GetAtt": [knowledge_base, "KnowledgeBaseId"]}},
    }


def test_experiences_share_a_knowledge_base(app):
    stack, pattern = _pattern(app)
    articles = KnowledgeBase(stack, "Articles", pattern=pattern, bucket=s3.Bucket(stack, "Docs"))
    _experience(stack, pattern, "Orders", knowledge_base=articles)
    _experience(stack, pattern, "Returns", knowledge_base=articles)

    _count(Template.from_stack(stack), Wisdom__KnowledgeBase=1, Wisdom__AIAgent=2)


def test_experience_prompt_reaches_the_agent_unchanged(app):
    stack, pattern = _pattern(app)
    _experience(stack, pattern)

    (prompt,) = Template.from_stack(stack).find_resources("AWS::Wisdom::AIPrompt").values()
    text = prompt["Properties"]["TemplateConfiguration"]["TextFullAIPromptEditTemplateConfiguration"]["Text"]

    assert text == PROMPT


def test_two_experiences_cannot_share_a_name(app):
    stack, pattern = _pattern(app)
    _experience(stack, pattern, "First", name="Orders")

    with pytest.raises(ValueError, match="already an experience"):
        _experience(stack, pattern, "Second", name="Orders")


def test_experience_needs_a_language_row_for_the_fallback_country(app):
    stack, pattern = _pattern(app, country_code_detection_fallback="+44")

    with pytest.raises(ValueError, match="fallback country code '\\+44'"):
        _experience(stack, pattern)

    # An experience can also name its own fallback.
    _experience(stack, pattern, "Other", fallback_country_code="+1")


def test_language_rows_must_share_their_columns(app):
    stack, pattern = _pattern(app)
    languages = {
        "+1": {"language_code": "en-US", "language_name": "English"},
        "+34": {"language_code": "es-ES"},
    }

    with pytest.raises(ValueError, match="same columns"):
        _experience(stack, pattern, languages=languages)


def test_phone_number_is_answered_by_one_experience(app):
    stack, pattern = _pattern(app)
    _experience(stack, pattern, "Orders", phone_number=pattern.phone_number)

    associations = [
        resource for resource in Template.from_stack(stack).find_resources("Custom::AWS").values()
        if "associatePhoneNumberContactFlow" in json.dumps(resource["Properties"].get("Create", ""))
    ]

    assert len(associations) == 1

    with pytest.raises(ValueError, match="already answered by 'Orders'"):
        _experience(stack, pattern, "Returns", phone_number=pattern.phone_number)


def test_agentic_voice_flow_needs_an_escalation_queue(app):
    stack, pattern = _pattern(app, escalation_queue=None)

    with pytest.raises(ValueError, match="ESCALATION_QUEUE_ARN"):
        _experience(stack, pattern)


# --- Hand-offs: an experience passes its callers to others ---------------------------------------

WHEN_ORDERS = "Transfer the customer to this agent when they want to order a pizza. The agent takes the order."
WHEN_RETURNS = "Transfer the customer to this agent when something was wrong with what they got."


def _front_desk(orders_prompt=PROMPT, orders_tool="PLACE_ORDER", when_orders=WHEN_ORDERS, front_desk=True):
    """A pattern, two experiences in a stack each, and one more that hands its
    callers to those two. Returns the template of every stack, and the app."""
    app = cdk.App()
    shared, pattern = _pattern(app)
    stacks = {name: cdk.Stack(app, name, env=ENV) for name in ("Orders", "Returns", "FrontDesk")}

    orders = _experience(stacks["Orders"], pattern, "Orders", prompt=orders_prompt, tools=[_tool(stacks["Orders"], orders_tool)])
    returns = _experience(stacks["Returns"], pattern, "Returns")

    if front_desk:
        _experience(
            stacks["FrontDesk"], pattern, "FrontDesk",
            handoffs=[Handoff(orders, when=when_orders), Handoff(returns, when=WHEN_RETURNS)],
        )

    assembly = app.synth()

    return {name: Template.from_stack(stack) for name, stack in {"Shared": shared, **stacks}.items()}, assembly


@pytest.fixture(scope="module")
def handing_over():
    return _front_desk()


def _only(template: Template, resource_type: str, where=lambda name, resource: True) -> tuple:
    """The logical ID and the resource of the one resource of that type (for which ``where`` holds)."""
    (found,) = [
        (name, resource) for name, resource in template.find_resources(resource_type).items() if where(name, resource)
    ]

    return found


def _read_from(template: Template, value: dict) -> dict:
    """How another stack reads ``value`` of this stack: through the export of it."""
    (export,) = [
        output["Export"]["Name"] for output in template.to_json().get("Outputs", {}).values() if output["Value"] == value
    ]

    return {"Fn::ImportValue": export}


def _profile_id(profile_arn: dict) -> dict:
    return {"Fn::Select": [3, {"Fn::Split": ["/", profile_arn]}]}


def _bindings(template: Template) -> dict:
    return template.find_resources("Custom::AgentSecurityProfile")


def test_an_experience_hands_its_callers_to_experiences_of_other_stacks(handing_over):
    """What Connect takes as a hand-off (seen in an account): a published
    version of the other agent, written "<agent ID>:<version number>". The
    agent as it was last saved is refused ("must reference an immutable
    numeric version")."""
    templates, assembly = handing_over
    _, agent = _only(templates["FrontDesk"], "AWS::Wisdom::AIAgent")
    handoffs = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["MultiAgentConfigurations"]

    assert [list(handoff) for handoff in handoffs] == [["HandoffAgentConfiguration"]] * 2
    assert [handoff["HandoffAgentConfiguration"]["Instruction"] for handoff in handoffs] == [
        {"Instruction": WHEN_ORDERS}, {"Instruction": WHEN_RETURNS},
    ]
    assert [handoff["HandoffAgentConfiguration"]["ImmediateHandoff"] for handoff in handoffs] == [False, False]

    # Each names the other agent by what the resource that publishes a version
    # of it, and attaches its security profile to that version, gives back.
    for handoff, other in zip(handoffs, ("Orders", "Returns")):
        binding, _ = _only(templates["FrontDesk"], "Custom::AgentSecurityProfile", lambda name, _: f"{other}VersionProfile" in name)

        assert handoff["HandoffAgentConfiguration"]["AgentTarget"] == {"AIAgentId": {"Fn::GetAtt": [binding, "AgentVersion"]}}

    # The one that hands over is deployed after the others, and reads from them.
    dependencies = {
        stack.stack_name: [dependency.id for dependency in stack.dependencies if not dependency.id.endswith(".assets")]
        for stack in assembly.stacks
    }

    assert dependencies == {
        "Shared": [], "Orders": ["Shared"], "Returns": ["Shared"], "FrontDesk": ["Shared", "Orders", "Returns"],
    }


def test_nothing_is_added_to_an_experience_that_callers_are_handed_to():
    """It is only read: everything a hand-off needs belongs to the experience
    that hands over, so the others are deployed and changed as before."""
    with_front_desk, _ = _front_desk()
    without, _ = _front_desk(front_desk=False)

    for stack in ("Shared", "Orders", "Returns"):
        assert with_front_desk[stack].to_json()["Resources"] == without[stack].to_json()["Resources"]

    assert set(with_front_desk["Orders"].to_json()["Outputs"]) > set(without["Orders"].to_json().get("Outputs", {}))


def test_a_handoff_names_a_version_published_for_it_that_has_the_agents_security_profile(handing_over):
    """An agent that is handed a conversation gets its permissions from the
    profile on the ARN of the version the hand-off names. With the profile on
    the agent only, its tool calls failed with "could not obtain an
    authorization token for the AI agent" (seen in an account)."""
    templates, _ = handing_over
    front_desk, orders = templates["FrontDesk"], templates["Orders"]

    orders_agent, _ = _only(orders, "AWS::Wisdom::AIAgent")
    orders_profile, _ = _only(orders, "AWS::Connect::SecurityProfile")
    version, published = _only(front_desk, "AWS::Wisdom::AIAgentVersion", lambda name, _: "OrdersVersion" in name)
    _, binding = _only(front_desk, "Custom::AgentSecurityProfile", lambda name, _: "OrdersVersionProfile" in name)

    assert published["Properties"]["AIAgentId"] == _read_from(orders, {"Fn::GetAtt": [orders_agent, "AIAgentId"]})

    properties = dict(binding["Properties"])
    properties.pop("ServiceToken")

    assert properties == {
        "InstanceId": _read_from(templates["Shared"], {"Fn::GetAtt": [_only(templates["Shared"], "AWS::Connect::Instance")[0], "Id"]}),
        "AgentArn": _read_from(orders, {"Fn::GetAtt": [orders_agent, "AIAgentArn"]}),
        "VersionNumber": {"Fn::GetAtt": [version, "VersionNumber"]},
        "SecurityProfileId": _profile_id(_read_from(orders, {"Fn::GetAtt": [orders_profile, "SecurityProfileArn"]})),
    }
    assert version in binding["DependsOn"]


def test_the_agent_that_hands_over_is_lent_the_security_profiles_of_the_others(handing_over):
    """A tool the other agent calls is also checked against the profiles of
    the agent that handed over: without theirs it failed with "Tool is not
    allowed" (seen in an account). They are lent where they were when it
    worked: on the agent and on its published version."""
    templates, _ = handing_over
    front_desk = templates["FrontDesk"]

    agent, _ = _only(front_desk, "AWS::Wisdom::AIAgent")
    version, _ = _only(front_desk, "AWS::Wisdom::AIAgentVersion", lambda name, _: "FrontDeskAgentVersion" in name)
    lent = {
        name: binding["Properties"] for name, binding in _bindings(front_desk).items()
        if binding["Properties"]["AgentArn"] == {"Fn::GetAtt": [agent, "AIAgentArn"]}
    }

    expected = []

    for other in ("Orders", "Returns"):
        profile, _ = _only(templates[other], "AWS::Connect::SecurityProfile")
        profile_id = _profile_id(_read_from(templates[other], {"Fn::GetAtt": [profile, "SecurityProfileArn"]}))
        expected += [(profile_id, None), (profile_id, {"Fn::GetAtt": [version, "VersionNumber"]})]

    assert [(properties["SecurityProfileId"], properties.get("VersionNumber")) for properties in lent.values()] == expected

    # One at a time, and after the agent's own profile: each of them changes
    # the security profiles of the same agent.
    own_binding, _ = _only(front_desk, "Custom::AWS")
    before = own_binding

    for name in lent:
        depends_on = front_desk.find_resources("Custom::AgentSecurityProfile")[name]["DependsOn"]

        assert before in depends_on and version in depends_on
        before = name


def _version_ids(templates: dict) -> dict:
    """The logical ID of the version the front desk publishes of each of the others."""
    return {
        other: _only(templates["FrontDesk"], "AWS::Wisdom::AIAgentVersion", lambda name, _: f"{other}Version" in name)[0]
        for other in ("Orders", "Returns")
    }


def test_a_change_to_an_experience_reaches_the_callers_who_are_handed_to_it(handing_over):
    """A hand-off names a version, and a version does not change. So a change
    to the other experience's agent makes the experience that hands over
    publish a new version of it and name that one."""
    as_it_was = _version_ids(handing_over[0])

    assert _version_ids(_front_desk()[0]) == as_it_was       # the same on every synth

    another_prompt = voice_agent_prompt(role="You take orders for a bakery.", instructions=["Ask what the customer wants."])
    changed = _version_ids(_front_desk(orders_prompt=another_prompt)[0])

    assert changed["Orders"] != as_it_was["Orders"] and changed["Returns"] == as_it_was["Returns"]

    changed = _version_ids(_front_desk(orders_tool="CANCEL_ORDER")[0])

    assert changed["Orders"] != as_it_was["Orders"] and changed["Returns"] == as_it_was["Returns"]

    # What the one that hands over says about the other is not a change to the other.
    assert _version_ids(_front_desk(when_orders="Transfer every customer who is hungry.")[0]) == as_it_was


def test_the_resources_of_a_handoff_can_be_created_in_some_order(handing_over):
    """CloudFormation refuses a template in which resources wait for each other in a circle."""
    resources = handing_over[0]["FrontDesk"].to_json()["Resources"]

    def named(value):
        if isinstance(value, dict):
            if "Ref" in value:
                yield value["Ref"]
            if "Fn::GetAtt" in value:
                yield value["Fn::GetAtt"][0]
            for item in value.values():
                yield from named(item)
        elif isinstance(value, list):
            for item in value:
                yield from named(item)

    waits_for = {
        name: {other for other in [*named(resource.get("Properties", {})), *resource.get("DependsOn", [])] if other in resources}
        for name, resource in resources.items()
    }
    created = set()

    while len(created) < len(resources):
        ready = {name for name, others in waits_for.items() if name not in created and others <= created}

        assert ready, f"these wait for each other: {sorted(set(resources) - created)}"
        created |= ready

    # The agent is only told about the others once their versions can be used.
    agent, _ = _only(handing_over[0]["FrontDesk"], "AWS::Wisdom::AIAgent")

    assert {name for name in _bindings(handing_over[0]["FrontDesk"]) if "VersionProfile" in name} <= waits_for[agent]


def test_the_function_that_attaches_profiles_can_only_reach_the_instance_and_its_agents(handing_over):
    templates, _ = handing_over
    _, policy = _only(templates["FrontDesk"], "AWS::IAM::Policy", lambda name, _: "ProfileBinderFn" in name)
    attach, read_agent = policy["Properties"]["PolicyDocument"]["Statement"]

    assert attach["Action"] == [
        "connect:AssociateSecurityProfiles", "connect:DisassociateSecurityProfiles", "connect:ListEntitySecurityProfiles",
    ]

    instance = _read_from(templates["Shared"], {"Fn::GetAtt": [_only(templates["Shared"], "AWS::Connect::Instance")[0], "Arn"]})
    assistant = _read_from(templates["Shared"], {"Fn::GetAtt": [_only(templates["Shared"], "AWS::Wisdom::Assistant")[0], "AssistantId"]})
    the_instance, everything_in_it, agents = attach["Resource"]

    assert the_instance == instance and everything_in_it == {"Fn::Join": ["", [instance, "/*"]]}
    # Every agent of the assistant, under each of its ARNs.
    assert agents["Fn::Join"][1][-3:] == [":wisdom:us-east-1:111122223333:ai-agent/", assistant, "/*"]
    # Connect does not accept this one limited to an agent (seen in a deployment).
    assert read_agent == {"Action": "wisdom:GetAIAgent", "Effect": "Allow", "Resource": "*"}


def test_an_experience_that_hands_nobody_over_has_none_of_it(app):
    stack, pattern = _pattern(app)
    _experience(stack, pattern)
    template = Template.from_stack(stack)

    _, agent = _only(template, "AWS::Wisdom::AIAgent")

    assert "MultiAgentConfigurations" not in agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]
    assert _bindings(template) == {}
    _count(template, Wisdom__AIAgentVersion=1)


def test_handoffs_connect_would_refuse_are_refused_before_anything_is_deployed(app):
    stack, pattern = _pattern(app)
    others = [_experience(stack, pattern, f"Desk{number}") for number in range(6)]

    with pytest.raises(ValueError, match="hands callers to 6 experiences; Connect allows 5"):
        _experience(stack, pattern, "TooMany", handoffs=[Handoff(other, when="Always.") for other in others])

    with pytest.raises(ValueError, match="hands callers to 'Desk0' more than once"):
        _experience(stack, pattern, "Twice", handoffs=[Handoff(others[0], when="Always."), Handoff(others[0], when="Never.")])

    with pytest.raises(ValueError, match="does not say when to hand callers to 'Desk0'"):
        _experience(stack, pattern, "Silent", handoffs=[Handoff(others[0], when="  ")])

    # One level: an agent that is handed a conversation cannot hand it on.
    front = _experience(stack, pattern, "Front", handoffs=[Handoff(others[0], when="Always.")])

    with pytest.raises(ValueError, match="cannot hand callers to 'Front', which hands callers on itself"):
        _experience(stack, pattern, "Lobby", handoffs=[Handoff(front, when="Always.")])

    elsewhere = cdk.Stack(app, "Elsewhere", env=ENV)
    another_pattern = ConnectPattern(elsewhere, "ConnectPattern", _props(instance=ConnectPatternProps.Instance(alias="another")))

    with pytest.raises(ValueError, match="cannot hand callers to 'Desk0': it belongs to another ConnectPattern"):
        _experience(elsewhere, another_pattern, "Stranger", handoffs=[Handoff(others[0], when="Always.")])

    # None of the refused ones left anything behind.
    assert sorted(pattern.experiences) == ["Desk0", "Desk1", "Desk2", "Desk3", "Desk4", "Desk5", "Front"]


# --- Contact flow ------------------------------------------------------------------------------

@pytest.fixture
def orders_flow(app) -> dict:
    stack, pattern = _pattern(app)
    languages = {"+1": LANGUAGES["+1"], "+34": LANGUAGES["+1"]}
    _experience(stack, pattern, languages=languages)

    return _flow(Template.from_stack(stack), "Orders")


def test_flow_is_fully_rendered_and_names_the_experience(orders_flow):
    assert "${" not in json.dumps(orders_flow)
    assert orders_flow["Metadata"]["name"] == "Orders"
    assert orders_flow["Metadata"]["ActionMetadata"]["Connect assistant"]["aiAgentName"] == "OrdersAgent-REFERENCE"


def test_flow_has_no_dangling_transitions(orders_flow):
    identifiers = {action["Identifier"] for action in orders_flow["Actions"]}
    targets = set()

    for action in orders_flow["Actions"]:
        transitions = action.get("Transitions", {})
        targets.add(transitions.get("NextAction"))
        targets.update(branch["NextAction"] for branch in transitions.get("Conditions", []))
        targets.update(branch["NextAction"] for branch in transitions.get("Errors", []))

    assert orders_flow["StartAction"] in identifiers
    assert targets - {None} <= identifiers
    assert set(orders_flow["Metadata"]["ActionMetadata"]) == identifiers


def test_flow_tells_the_country_code_lambda_which_rows_the_experience_has(orders_flow):
    extract = _action(orders_flow, "InvokeLambdaFunction", "Extract country code")

    assert extract["Parameters"]["LambdaInvocationAttributes"] == {
        "supported_country_codes": "+1,+34",
        "fallback_country_code": "+1",
    }


def test_escalate_transfers_the_contact_to_the_queue(orders_flow):
    set_queue = _action(orders_flow, "UpdateContactTargetQueue")
    transfer = _action(orders_flow, "TransferContactToQueue")

    assert set_queue["Transitions"]["NextAction"] == transfer["Identifier"]


def test_escalate_sets_the_flow_the_caller_waits_in_before_the_transfer(orders_flow):
    tool_used = _action(orders_flow, "Compare", "Check contact attributes")
    set_hold_flow = _action(orders_flow, "UpdateContactEventHooks")
    set_queue = _action(orders_flow, "UpdateContactTargetQueue")

    (on_escalate,) = [
        branch["NextAction"] for branch in tool_used["Transitions"]["Conditions"]
        if branch["Condition"]["Operands"] == ["Escalate"]
    ]

    assert on_escalate == set_hold_flow["Identifier"]
    # The hold flow of the pattern, for the "customer in queue" event only.
    assert set_hold_flow["Parameters"] == {"EventHooks": {"CustomerQueue": "REFERENCE"}}
    assert set_hold_flow["Transitions"]["NextAction"] == set_queue["Identifier"]
    # If the hold flow cannot be set, the caller is still handed to a person.
    assert set_hold_flow["Transitions"]["Errors"] == [
        {"NextAction": set_queue["Identifier"], "ErrorType": "NoMatchingError"},
    ]


def test_experience_in_another_stack_waits_in_the_hold_flow_of_the_pattern(app):
    shared, pattern = _pattern(app)
    orders = cdk.Stack(app, "Orders", env=ENV)
    _experience(orders, pattern)
    app.synth()

    (flow,) = Template.from_stack(orders).find_resources("AWS::Connect::ContactFlow").values()
    hold_flow_arn = shared.resolve(pattern.escalation_hold_flow.attr_contact_flow_arn)
    exported = [
        output["Export"]["Name"]
        for output in Template.from_stack(shared).to_json()["Outputs"].values()
        if output["Value"] == hold_flow_arn
    ]

    assert len(exported) == 1
    assert {"Fn::ImportValue": exported[0]} in flow["Properties"]["Content"]["Fn::Join"][1]


def test_render_flow_template_replaces_text_and_object_placeholders():
    template = '{"name": "${NAME}", "parameters": "${PARAMETERS}"}'

    content = render_flow_template(template, {"NAME": "Support", "PARAMETERS": {"a": "b"}})

    assert json.loads(content) == {"name": "Support", "parameters": {"a": "b"}}


def test_render_flow_template_rejects_a_placeholder_without_value():
    with pytest.raises(ValueError, match="MISSING"):
        render_flow_template('{"name": "${MISSING}"}', {})


# --- Voice profile ------------------------------------------------------------------------------

def _with_voice(app, voice=None, **experience):
    stack, pattern = _pattern(app, voice=voice)
    _experience(stack, pattern, **experience)

    return pattern, Template.from_stack(stack)


def _bot_locales(template: Template) -> list:
    (bot,) = template.find_resources("AWS::Lex::Bot").values()

    return bot["Properties"]["BotLocales"]


def _lex_session_attributes(template: Template) -> dict:
    return _action(_flow(template, "Orders"), "ConnectParticipantWithLexBot")["Parameters"]["LexSessionAttributes"]


@pytest.mark.parametrize("provider", ["amazon", "deepgram", "elevenlabs"])
def test_set_voice_block_follows_the_voice_provider(app, provider):
    pattern, template = _with_voice(app, VoiceProfile(provider=provider))
    parameters = _action(_flow(template, "Orders"), "UpdateContactTextToSpeechVoice")["Parameters"]

    assert parameters["TextToSpeechVoice"] == f"$.DataTables.LangConfig.{provider}_voice"
    assert parameters["TextToSpeechEngine"] == f"$.DataTables.LangConfig.{provider}_model"
    assert ("ExternalCredentialSecretARN" in parameters) == (provider != "amazon")
    assert (pattern.voice_provider_secret is None) == (provider == "amazon")


def test_voice_provider_shorthand_still_selects_the_provider(app):
    _, pattern = _pattern(app, voice_provider="elevenlabs")

    assert pattern.voice == VoiceProfile(provider="elevenlabs")
    assert pattern.voice_provider == "elevenlabs"


def test_default_voice_profile_leaves_the_bot_as_lex_creates_it(app):
    _, template = _with_voice(app)

    assert all("SpeechRecognitionSettings" not in locale for locale in _bot_locales(template))

    (version,) = template.find_resources("AWS::Lex::BotVersion").values()
    assert "Speech recognition" not in json.dumps(version["Properties"]["Description"])


def test_deepgram_speech_to_text_is_set_on_every_bot_locale(app):
    pattern, template = _with_voice(app, VoiceProfile.deepgram(speech_to_text=True))
    secret = cdk.Stack.of(pattern).resolve(pattern.voice_provider_secret.secret_arn)
    locales = _bot_locales(template)

    assert [locale["LocaleId"] for locale in locales] == ["en_US", "es_ES"]

    for locale in locales:
        assert locale["SpeechRecognitionSettings"] == {
            "SpeechModelPreference": "Deepgram",
            "SpeechModelConfig": {
                "DeepgramConfig": {"ApiTokenSecretArn": secret, "ModelId": "nova-3-general"},
            },
        }

    # A bot version never changes, so the new settings need a new one.
    (version,) = template.find_resources("AWS::Lex::BotVersion").values()
    assert "; Speech recognition: Deepgram:nova-3-general" in json.dumps(version["Properties"]["Description"])


def test_advanced_speech_recognition_for_amazon_voices(app):
    _, template = _with_voice(app, VoiceProfile.amazon(advanced_speech_recognition=True))

    for locale in _bot_locales(template):
        assert locale["SpeechRecognitionSettings"] == {"SpeechModelPreference": "Advanced"}


def test_default_turn_taking(app):
    _, template = _with_voice(app)

    assert _lex_session_attributes(template) == {
        "x-amz-lex:q-in-connect:ai-agent-arn": "REFERENCE",
        "x-amz-lex:q-in-connect:session-arn": "$.Wisdom.SessionArn",
        "x-amz-lex:audio:start-timeout-ms:*:*": "5000",
        "x-amz-lex:audio:end-timeout-ms:*:*": "1500",
        "x-amz-lex:audio:max-length-ms:*:*": "30000",
    }


def test_turn_taking_of_the_voice_profile_applies_to_every_experience(app):
    turn_taking = TurnTaking(end_of_turn_timeout_ms=640, end_of_turn_confidence=0.8, barge_in=True,
                             language_hints=("es", "en-US"))
    _, template = _with_voice(app, VoiceProfile.amazon(advanced_speech_recognition=True, turn_taking=turn_taking))
    attributes = _lex_session_attributes(template)

    assert attributes["x-amz-lex:audio:end-timeout-ms:*:*"] == "640"
    assert attributes["x-amz-lex:allow-interrupt:*:*"] == "true"
    assert attributes["x-amz-lex:audio:end-confidence-threshold:*:*"] == "0.8"
    assert attributes["x-amz-lex:audio:locale-override"] == "es,en-US"


def test_an_experience_can_have_its_own_turn_taking(app):
    _, template = _with_voice(app, turn_taking=TurnTaking(end_of_turn_timeout_ms=4000, barge_in=False))
    attributes = _lex_session_attributes(template)

    assert attributes["x-amz-lex:audio:end-timeout-ms:*:*"] == "4000"
    assert attributes["x-amz-lex:allow-interrupt:*:*"] == "false"


def test_api_key_is_stored_in_the_secret_of_the_selected_provider(app):
    stack, _ = _pattern(app, voice=VoiceProfile.deepgram(api_key=cdk.SecretValue.unsafe_plain_text("dg-key")))
    secrets = Template.from_stack(stack).find_resources("AWS::SecretsManager::Secret").values()
    with_key = [secret["Properties"] for secret in secrets if "SecretString" in secret["Properties"]]

    assert len(with_key) == 1
    assert with_key[0]["Description"].startswith("deepgram")
    assert json.loads(with_key[0]["SecretString"]) == {"apiToken": "dg-key"}


@pytest.mark.parametrize("voice, secrets", [
    (None, []),
    (VoiceProfile.amazon(advanced_speech_recognition=True), []),
    (VoiceProfile.elevenlabs(), ["elevenlabs"]),
    (VoiceProfile.deepgram(speech_to_text=True), ["deepgram"]),
    # Deepgram listens, another provider speaks.
    (VoiceProfile(provider="amazon", speech_recognition="Deepgram", speech_to_text_model="nova-3-general"), ["deepgram"]),
    (VoiceProfile(provider="elevenlabs", speech_recognition="Deepgram", speech_to_text_model="nova-3-general"),
     ["deepgram", "elevenlabs"]),
])
def test_only_the_secrets_the_voice_profile_needs_are_created(app, voice, secrets):
    stack, _ = _pattern(app, voice=voice)
    template = Template.from_stack(stack)

    descriptions = sorted(
        secret["Properties"]["Description"].split()[0]
        for secret in template.find_resources("AWS::SecretsManager::Secret").values()
    )

    assert descriptions == secrets

    # One key for the voice secrets, next to the Customer Profiles key.
    template.resource_count_is("AWS::KMS::Key", 2 if secrets else 1)


def test_turn_taking_rejects_values_lex_would_reject():
    with pytest.raises(ValueError, match="0.5 and 0.9"):
        TurnTaking(end_of_turn_confidence=0.95)


# --- Outbound caller ----------------------------------------------------------------------------

def test_outbound_caller_can_run_any_experience_of_the_instance(app):
    stack, pattern = _pattern(app)
    OutboundCaller(stack, "OutboundCaller", pattern=pattern)

    functions = Template.from_stack(stack).find_resources(
        "AWS::Lambda::Function", {"Properties": {"Environment": {"Variables": {"SOURCE_PHONE": {}}}}},
    )

    (function,) = functions.values()
    assert set(function["Properties"]["Environment"]["Variables"]) == {"INSTANCE_ID", "SOURCE_PHONE"}


def test_outbound_caller_needs_a_phone_number(app):
    stack, pattern = _pattern(app, phone_number=None)

    with pytest.raises(ValueError, match="phone number"):
        OutboundCaller(stack, "OutboundCaller", pattern=pattern)


# --- Prompt builder -----------------------------------------------------------------------------

def test_voice_agent_prompt_has_the_shape_connect_expects():
    yaml = pytest.importorskip("yaml")

    prompt = yaml.safe_load(voice_agent_prompt(
        role="You are a support agent.",
        instructions=["Greet the customer.", "Call the tool with:\n- customer_address: the value"],
        knowledge_base_language="English",
    ))

    system = prompt["system"]

    assert system.startswith("You are a support agent.")
    assert "{{$.toolConfigurationList}}" in system
    assert "- language_name: {{$.Custom.language_name}}" in system
    assert "1. Greet the customer.\n2. Call the tool with:\n   - customer_address: the value" in system
    assert "MUST be written entirely in <language_name>" in system
    assert prompt["messages"] == ["{{$.conversationHistory}}", {"role": "assistant", "content": "<message>"}]


def test_voice_agent_prompt_can_leave_the_agent_free_to_say_nothing():
    """A prompt that ends with an opened message makes every reply start with
    something said. An agent that took a conversation back from another one
    then said a second goodbye, whatever its instructions (heard on a call).
    Ending the prompt with the conversation is a form Connect documents."""
    yaml = pytest.importorskip("yaml")
    arguments = dict(role="You pass callers on.", instructions=["Pass the caller on."])

    silent = yaml.safe_load(voice_agent_prompt(**arguments, message_prefill=False))
    spoken = yaml.safe_load(voice_agent_prompt(**arguments))

    assert silent["messages"] == ["{{$.conversationHistory}}"]
    assert spoken["messages"] == ["{{$.conversationHistory}}", {"role": "assistant", "content": "<message>"}]

    # It still wraps what it says in <message> tags, and is told that it may say nothing.
    exception = "Exception to the acknowledgment before a tool call"

    assert "All spoken responses MUST be wrapped in <message> tags." in silent["system"]
    assert exception in silent["system"] and exception not in spoken["system"]
    assert silent["system"].index(exception) < silent["system"].index("</message_format>")

    # Nothing else is different.
    added = [line for line in silent["system"].splitlines() if line not in spoken["system"].splitlines()]

    assert len(added) == 1 and added[0].startswith(exception)


def test_voice_agent_prompt_takes_instructions_as_a_ready_text():
    prompt = voice_agent_prompt(role="You take orders.", instructions="1. Ask.\n2. Confirm.\n")

    assert "<instructions>\n  1. Ask.\n  2. Confirm.\n  </instructions>" in prompt


def test_voice_agent_prompt_can_follow_the_callers_language():
    prompt = voice_agent_prompt(
        role="You are a support agent.",
        instructions=["Greet the customer."],
        follow_caller_language=["English", "Spanish"],
    )

    assert "supports the following languages: English, Spanish." in prompt
    assert "MUST be written entirely in <language_name>" not in prompt


# --- The constructs are agnostic ----------------------------------------------------------------

def test_the_pattern_knows_nothing_about_the_samples_business():
    """The constructs are meant to be reused for any use case, so the words of
    the sample's use case must stay out of them."""
    package = REPO_ROOT / "connect_pattern"
    files = [*package.rglob("*.py"), *package.rglob("*.json")]
    domain_words = ("charger", "technician", "customersupport", "customer_support")

    leaks = [
        f"{path.relative_to(REPO_ROOT)}: {word}"
        for path in files
        for word in domain_words
        if word in path.read_text().lower()
    ]

    assert leaks == []


def test_the_flow_template_carries_no_name_from_a_past_deployment():
    template = AGENTIC_VOICE_FLOW_PATH.read_text()

    assert "ConnectStack" not in template
    assert '"displayName": "${SESSION_DATA_UPDATER_FUNC_NAME}"' in template


def test_the_flow_template_ships_with_the_pattern():
    assert AGENTIC_VOICE_FLOW_PATH.is_file()
    assert REPO_ROOT / "connect_pattern" in AGENTIC_VOICE_FLOW_PATH.parents


# --- The sample app: a shared stack and one stack per experience -------------------------------

@pytest.fixture(scope="module")
def sample():
    app = cdk.App()
    shared = SharedStack(app, "AgenticConnectStack", env=ENV)

    stacks = {
        "AgenticConnectStack": shared,
        "CustomerSupportStack": CustomerSupportStack(app, "CustomerSupportStack", shared=shared, env=ENV),
        "TechnicianVisitStack": TechnicianVisitStack(app, "TechnicianVisitStack", shared=shared, env=ENV),
        "ChargerDoctorStack": ChargerDoctorStack(app, "ChargerDoctorStack", shared=shared, env=ENV),
    }
    stacks["FrontDoorStack"] = FrontDoorStack(
        app, "FrontDoorStack",
        shared=shared,
        experiences=[stacks[name].experience for name in ("CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack")],
        env=ENV,
    )

    assembly = app.synth()
    templates = {name: Template.from_stack(stack) for name, stack in stacks.items()}

    return assembly, templates


def test_sample_shared_stack_holds_only_what_is_shared(sample):
    _, templates = sample

    _count(
        templates["AgenticConnectStack"],
        Connect__Instance=1, Connect__PhoneNumber=1, Lex__Bot=1, Wisdom__Assistant=1, Wisdom__KnowledgeBase=1,
        Wisdom__AIAgent=0, Connect__DataTable=0, BedrockAgentCore__Gateway=0,
    )
    assert _flow_types(templates["AgenticConnectStack"]) == ["CUSTOMER_QUEUE"]


@pytest.mark.parametrize("stack, experience, gateways, dynamodb_tables", [
    ("CustomerSupportStack", "CustomerSupport", 0, 0),
    ("TechnicianVisitStack", "TechnicianVisit", 1, 1),
    ("ChargerDoctorStack", "ChargerDoctor", 2, 1),
    ("FrontDoorStack", "FrontDoor", 0, 0),
])
def test_sample_experience_stacks_hold_one_experience_each(sample, stack, experience, gateways, dynamodb_tables):
    _, templates = sample
    template = templates[stack]

    _count(
        template,
        Wisdom__AIAgent=1, Connect__ContactFlow=1, Connect__DataTable=1, Connect__DataTableRecord=2,
        BedrockAgentCore__Gateway=gateways, DynamoDB__Table=dynamodb_tables,
        Connect__Instance=0, Lex__Bot=0, Wisdom__KnowledgeBase=0,
    )

    template.has_resource_properties("AWS::Wisdom::AIAgent", {"Name": _in_this_deployment(f"{experience}Agent")})
    assert "${" not in json.dumps(_flow(template, experience))


def test_sample_experience_stacks_depend_on_the_shared_stack_and_the_front_door_on_them_all(sample):
    assembly, _ = sample

    dependencies = {
        stack.stack_name: [dependency.id for dependency in stack.dependencies if not dependency.id.endswith(".assets")]
        for stack in assembly.stacks
    }

    assert dependencies == {
        "AgenticConnectStack": [],
        "CustomerSupportStack": ["AgenticConnectStack"],
        "TechnicianVisitStack": ["AgenticConnectStack"],
        "ChargerDoctorStack": ["AgenticConnectStack"],
        "FrontDoorStack": ["AgenticConnectStack", "CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack"],
    }


def test_sample_front_door_hands_callers_to_the_other_three_experiences(sample):
    _, templates = sample
    front_door = templates["FrontDoorStack"]
    when = json.loads((REPO_ROOT / "assets" / "front_door" / "handoffs.json").read_text())

    _, agent = _only(front_door, "AWS::Wisdom::AIAgent")
    configuration = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]
    handoffs = [handoff["HandoffAgentConfiguration"] for handoff in configuration["MultiAgentConfigurations"]]
    others = ["CustomerSupport", "TechnicianVisit", "ChargerDoctor"]

    assert [handoff["Instruction"]["Instruction"] for handoff in handoffs] == [when[other] for other in others]
    assert sorted(when) == sorted(others)

    for handoff, other in zip(handoffs, others):
        binding, _ = _only(front_door, "Custom::AgentSecurityProfile", lambda name, _: f"{other}VersionProfile" in name)

        assert handoff["AgentTarget"] == {"AIAgentId": {"Fn::GetAtt": [binding, "AgentVersion"]}}

    # It only passes callers on: it has no tool but the two that give the contact back.
    assert [tool["ToolName"] for tool in configuration["ToolConfigurations"]] == ["Complete", "Escalate"]
    # One version of its own, and one of each agent it hands callers to.
    _count(front_door, Wisdom__AIAgentVersion=4)
    # The others' profiles on their version (3), and lent to its agent and to its version (6).
    assert len(_bindings(front_door)) == 9


def test_sample_front_door_is_the_one_agent_that_can_say_nothing(sample):
    """It ends the call when another agent gives the conversation back, after
    that agent's goodbye. The agents that talk to the caller start every
    reply with something said."""
    yaml = pytest.importorskip("yaml")
    _, templates = sample
    ends_with = {}

    for stack in ("CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack", "FrontDoorStack"):
        _, prompt = _only(templates[stack], "AWS::Wisdom::AIPrompt")
        text = prompt["Properties"]["TemplateConfiguration"]["TextFullAIPromptEditTemplateConfiguration"]["Text"]
        ends_with[stack] = yaml.safe_load(text)["messages"][-1]

    opened_message = {"role": "assistant", "content": "<message>"}

    assert ends_with == {
        "CustomerSupportStack": opened_message, "TechnicianVisitStack": opened_message,
        "ChargerDoctorStack": opened_message, "FrontDoorStack": "{{$.conversationHistory}}",
    }

    _, prompt = _only(templates["FrontDoorStack"], "AWS::Wisdom::AIPrompt")
    instructions = prompt["Properties"]["TemplateConfiguration"]["TextFullAIPromptEditTemplateConfiguration"]["Text"]

    assert instructions.count("say NOTHING: emit no <message> at all in that reply") == 2


def test_sample_agents_answer_sooner_than_the_pattern_does_by_default(sample):
    """The voice profile of the shared stack sets how long a caller may stay
    silent before their turn is over, for every experience. With the
    pattern's 1.5 seconds the agent felt slow to answer on a call."""
    _, templates = sample
    waits = {}

    for stack, experience in [
        ("CustomerSupportStack", "CustomerSupport"), ("TechnicianVisitStack", "TechnicianVisit"),
        ("ChargerDoctorStack", "ChargerDoctor"), ("FrontDoorStack", "FrontDoor"),
    ]:
        listen = _action(_flow(templates[stack], experience), "ConnectParticipantWithLexBot")
        waits[stack] = listen["Parameters"]["LexSessionAttributes"]["x-amz-lex:audio:end-timeout-ms:*:*"]

    assert set(waits.values()) == {"800"}, waits


def test_sample_shared_stack_prints_what_is_needed_after_a_deploy(sample):
    _, templates = sample
    outputs = templates["AgenticConnectStack"].to_json()["Outputs"]

    assert {"PhoneNumber", "OutboundCallerFunctionName", "ConnectLoginUrl"} <= set(outputs)

    # The alias, and with it the login address, is unique to the deployment.
    login_url = json.dumps(outputs["ConnectLoginUrl"]["Value"])
    assert "https://agentic-connect-experience-" in login_url and "AWS::StackId" in login_url


def test_sample_asks_for_the_admin_password_at_deploy_time(sample):
    _, templates = sample
    parameters = templates["AgenticConnectStack"].to_json()["Parameters"]

    assert parameters["ConnectAdminPassword"]["NoEcho"] is True


def test_sample_grants_permissions_on_every_resource_only_where_it_has_to(sample):
    _, templates = sample

    wildcards = {
        (name, json.dumps(statement["Action"]))
        for name, template in templates.items()
        for policy in template.find_resources("AWS::IAM::Policy").values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if statement.get("Resource") == "*"
    }

    experiences = ["CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack", "FrontDoorStack"]

    assert wildcards == {
        # Connect refuses to attach a security profile to an agent unless this
        # permission is held on every resource (seen in a deployment).
        *[(stack, '"wisdom:GetAIAgent"') for stack in experiences],
        # The form that has been through a deployment; narrowing it has not.
        ("FrontDoorStack",
         '["connect:AssociatePhoneNumberContactFlow", "connect:DisassociatePhoneNumberContactFlow"]'),
        # Speech synthesis has no resource to name.
        ("AgenticConnectStack", '"polly:SynthesizeSpeech"'),
    }


def test_a_failed_association_can_be_rolled_back(sample):
    """Removing an association that was never made must not fail, or a failed
    deployment gets stuck."""
    _, templates = sample

    for stack in ("CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack", "FrontDoorStack"):
        deletes = [
            json.dumps(resource["Properties"]["Delete"])
            for resource in templates[stack].find_resources("Custom::AWS").values()
        ]

        assert deletes and all("ignoreErrorCodesMatching" in delete for delete in deletes)


def test_sample_phone_number_is_answered_by_the_front_door(sample):
    """One number reaches every experience: the front door answers it and
    hands the caller to the experience that deals with what they need."""
    _, templates = sample

    answering = [
        name for name, template in templates.items()
        if "associatePhoneNumberContactFlow" in json.dumps(template.to_json())
    ]

    assert answering == ["FrontDoorStack"]

    front_door = templates["FrontDoorStack"]
    flow, _ = _only(front_door, "AWS::Connect::ContactFlow")
    _, association = _only(
        front_door, "Custom::AWS", lambda _, resource: "associatePhoneNumberContactFlow" in json.dumps(resource["Properties"]),
    )

    assert json.dumps({"Fn::GetAtt": [flow, "ContactFlowArn"]}) in json.dumps(association["Properties"]["Create"])


def test_sample_agents_search_the_shared_support_articles(sample):
    _, templates = sample

    for stack, searches in [
        ("CustomerSupportStack", True), ("ChargerDoctorStack", True), ("TechnicianVisitStack", False), ("FrontDoorStack", False),
    ]:
        (agent,) = templates[stack].find_resources("AWS::Wisdom::AIAgent").values()
        tools = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["ToolConfigurations"]

        # The two tools that give the contact back have no tool ID.
        assert ("aws_service__qconnect_Retrieve" in [tool.get("ToolId") for tool in tools]) == searches


def test_sample_prompts_name_the_two_tools_that_give_the_contact_back_as_the_agent_has_them(sample):
    _, templates = sample

    for stack in ["CustomerSupportStack", "ChargerDoctorStack", "TechnicianVisitStack", "FrontDoorStack"]:
        (agent,) = templates[stack].find_resources("AWS::Wisdom::AIAgent").values()
        (prompt,) = templates[stack].find_resources("AWS::Wisdom::AIPrompt").values()
        tools = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["ToolConfigurations"]
        text = prompt["Properties"]["TemplateConfiguration"]["TextFullAIPromptEditTemplateConfiguration"]["Text"]

        for tool in [tool["ToolName"] for tool in tools if tool["ToolType"] == "RETURN_TO_CONTROL"]:
            assert f'"{tool}"' in text, f"{stack}: the prompt never tells the agent to use {tool}"
            # The tools used to be "COMPLETE" and "ESCALATE": a prompt that still said
            # so would name a tool the agent does not have.
            assert not re.search(rf"\b{tool.upper()}\b", text), f"{stack}: the prompt calls {tool} {tool.upper()}"
