"""Synth tests of the constructs and of the sample app. Nothing is deployed."""

import json

import aws_cdk as cdk
import pytest
from aws_cdk import aws_bedrockagentcore as agentcore, aws_lambda as _lambda, aws_s3 as s3
from aws_cdk.assertions import Template

from conftest import ENV, REPO_ROOT
from connect_pattern import (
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
from stacks import ChargerDoctorStack, CustomerSupportStack, SharedStack, TechnicianVisitStack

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


def _count(template: Template, **expected) -> None:
    for resource_type, count in expected.items():
        template.resource_count_is("AWS::" + resource_type.replace("__", "::"), count)


# --- ConnectPattern: what is shared -----------------------------------------------------

def test_pattern_creates_what_is_shared_and_no_experience(app):
    stack, pattern = _pattern(app)
    template = Template.from_stack(stack)

    _count(
        template,
        Connect__Instance=1, Connect__PhoneNumber=1, Connect__Queue=1, CustomerProfiles__Domain=1,
        Wisdom__Assistant=1, Lex__Bot=1, Lex__BotAlias=1,
        Wisdom__AIAgent=0, Connect__ContactFlow=0, Connect__DataTable=0,
    )

    assert pattern.experiences == {}
    template.has_resource_properties("AWS::Wisdom::Assistant", {"Name": "my-contact-center-assistant"})


def test_only_what_the_props_ask_for_is_created(app):
    stack, pattern = _pattern(app, phone_number=None, escalation_queue=None)

    assert pattern.phone_number is None and pattern.escalation_queue is None
    _count(Template.from_stack(stack), Connect__PhoneNumber=0, Connect__Queue=0)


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
        json.dumps(resource["Properties"]["Update"])
        for resource in template.find_resources("Custom::AWS").values()
    ]

    return pattern, user["Properties"], lookups


def test_admin_user_takes_the_escalated_contacts(app):
    pattern, user, lookups = _admin_user(app)
    stack = cdk.Stack.of(pattern)

    assert user["Username"] == "admin"
    assert user["Password"] == "Passw0rd-for-tests"
    assert user["RoutingProfileArn"] == stack.resolve(pattern.escalation_routing_profile.attr_routing_profile_arn)

    # Only the built-in Admin security profile has to be looked up.
    assert len(lookups) == 1 and "searchSecurityProfiles" in lookups[0] and "Admin" in lookups[0]


def test_admin_user_gets_the_basic_routing_profile_without_an_escalation_queue(app):
    pattern, _, lookups = _admin_user(app, escalation_queue=None)

    assert pattern.escalation_routing_profile is None
    assert any("searchRoutingProfiles" in lookup and "Basic Routing Profile" in lookup for lookup in lookups)


def test_bot_and_alias_carry_the_tag_connect_looks_for(app):
    stack, _ = _pattern(app)
    template = Template.from_stack(stack)
    tag = {"Key": "AmazonConnectEnabled", "Value": "True"}

    (bot,) = template.find_resources("AWS::Lex::Bot").values()
    (alias,) = template.find_resources("AWS::Lex::BotAlias").values()

    assert tag in bot["Properties"]["BotTags"]
    assert tag in alias["Properties"]["BotAliasTags"]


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

    template.has_resource_properties("AWS::Wisdom::AIAgent", {"Name": "OrdersAgent"})
    template.has_resource_properties("AWS::Wisdom::AIPrompt", {"Name": "OrdersPrompt"})
    template.has_resource_properties("AWS::Connect::DataTable", {"Name": "OrdersDataTable"})
    template.has_resource_properties("AWS::Connect::SecurityProfile", {"SecurityProfileName": "OrdersAgentSP"})
    _count(template, BedrockAgentCore__Gateway=1, Connect__ContactFlow=1, Connect__DataTableRecord=1)


def test_experience_in_its_own_stack_only_reads_from_the_pattern(app):
    shared, pattern = _pattern(app)
    orders = cdk.Stack(app, "Orders", env=ENV)
    _experience(orders, pattern, tools=[_tool(orders)])

    assembly = app.synth()
    shared_template = Template.from_stack(shared)
    orders_template = Template.from_stack(orders)

    # Everything the experience owns is in its stack, nothing in the shared one.
    _count(shared_template, Wisdom__AIAgent=0, Connect__ContactFlow=0, Connect__DataTable=0, BedrockAgentCore__Gateway=0)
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
    assert [tool["ToolId"] for tool in tools[:2]] == ["COMPLETE", "ESCALATE"]
    assert tools[-1]["ToolId"] == "aws_service__qconnect_Retrieve"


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
    assert orders_flow["Metadata"]["ActionMetadata"]["Connect assistant"]["aiAgentName"] == "OrdersAgent"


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
    assert "Description" not in version["Properties"]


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
    assert version["Properties"]["Description"] == "Speech recognition: Deepgram:nova-3-general"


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

    assembly = app.synth()
    templates = {name: Template.from_stack(stack) for name, stack in stacks.items()}

    return assembly, templates


def test_sample_shared_stack_holds_only_what_is_shared(sample):
    _, templates = sample

    _count(
        templates["AgenticConnectStack"],
        Connect__Instance=1, Connect__PhoneNumber=1, Lex__Bot=1, Wisdom__Assistant=1, Wisdom__KnowledgeBase=1,
        Wisdom__AIAgent=0, Connect__ContactFlow=0, Connect__DataTable=0, BedrockAgentCore__Gateway=0,
    )


@pytest.mark.parametrize("stack, experience, gateways, dynamodb_tables", [
    ("CustomerSupportStack", "CustomerSupport", 0, 0),
    ("TechnicianVisitStack", "TechnicianVisit", 1, 1),
    ("ChargerDoctorStack", "ChargerDoctor", 2, 1),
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

    template.has_resource_properties("AWS::Wisdom::AIAgent", {"Name": f"{experience}Agent"})
    assert "${" not in json.dumps(_flow(template, experience))


def test_sample_experience_stacks_depend_only_on_the_shared_stack(sample):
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
    }


def test_sample_shared_stack_prints_what_is_needed_after_a_deploy(sample):
    _, templates = sample
    outputs = templates["AgenticConnectStack"].to_json()["Outputs"]

    assert {"PhoneNumber", "OutboundCallerFunctionName", "ConnectLoginUrl"} <= set(outputs)
    assert outputs["ConnectLoginUrl"]["Value"] == "https://agentic-connect-experience.my.connect.aws"


def test_sample_grants_no_permission_on_every_resource(sample):
    _, templates = sample

    wildcards = [
        (name, statement["Action"])
        for name, template in templates.items()
        for policy in template.find_resources("AWS::IAM::Policy").values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if statement.get("Resource") == "*"
    ]

    assert wildcards == []


def test_sample_phone_number_is_answered_by_customer_support(sample):
    _, templates = sample

    answering = [
        name for name, template in templates.items()
        if "associatePhoneNumberContactFlow" in json.dumps(template.to_json())
    ]

    assert answering == ["CustomerSupportStack"]


def test_sample_agents_search_the_shared_support_articles(sample):
    _, templates = sample

    for stack, searches in [("CustomerSupportStack", True), ("ChargerDoctorStack", True), ("TechnicianVisitStack", False)]:
        (agent,) = templates[stack].find_resources("AWS::Wisdom::AIAgent").values()
        tools = agent["Properties"]["Configuration"]["OrchestrationAIAgentConfiguration"]["ToolConfigurations"]

        assert ("aws_service__qconnect_Retrieve" in [tool["ToolId"] for tool in tools]) == searches
