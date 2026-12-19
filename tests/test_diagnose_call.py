"""Tests of ``scripts/diagnose_call.py``.

No AWS call is made. The stand-in clients check every call the script makes,
and every answer the test gives it, against the API model that ships with
boto3: a parameter or a field that does not exist fails the test.
"""

import datetime
import json
import urllib.parse

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator

from conftest import load_handler

NOW = datetime.datetime.now(datetime.timezone.utc)
INSTANCE_ID = "11111111-1111-1111-1111-111111111111"
INSTANCE_ARN = f"arn:aws:connect:us-east-1:111122223333:instance/{INSTANCE_ID}"
ASSISTANT_ID = "22222222-2222-2222-2222-222222222222"
ASSISTANT_ARN = f"arn:aws:wisdom:us-east-1:111122223333:assistant/{ASSISTANT_ID}"
KNOWLEDGE_BASE_ID = "33333333-3333-3333-3333-333333333333"
KNOWLEDGE_BASE_ARN = f"arn:aws:wisdom:us-east-1:111122223333:knowledge-base/{KNOWLEDGE_BASE_ID}"
ASSOCIATION_ID = "44444444-4444-4444-4444-444444444444"
AGENT_ID = "55555555-5555-5555-5555-555555555555"
AGENT = f"arn:aws:wisdom:us-east-1:111122223333:ai-agent/{ASSISTANT_ID}/{AGENT_ID}"
# The service gives the ARN of an agent with the $LATEST qualifier (seen in an
# account); a published version has its number there instead.
AGENT_ARN = f"{AGENT}:$LATEST"
VERSION_1_ARN = f"{AGENT}:1"
CONTACT_ID = "66666666-6666-6666-6666-666666666666"
SESSION_ID = "77777777-7777-7777-7777-777777777777"
PROFILE_ID = "88888888-8888-8888-8888-888888888888"
CONNECT_TAG = {"AmazonConnectEnabled": "True"}


class StandInClient:
    """Answers like a boto3 client, from ``answers`` (operation -> response).
    Calls and answers that do not fit the real API fail the test."""

    def __init__(self, service: str, answers: dict):
        self._real = boto3.client(service, region_name="us-east-1")
        self._answers = answers
        self.calls = []

    def _check(self, value, shape, what):
        report = ParamValidator().validate(value, shape)

        assert not report.has_errors(), f"{what}: {report.generate_report()}"

        self._check_enums(value, shape, what)

    def _check_enums(self, value, shape, what):
        """botocore leaves the values of an enum to the service; check them here."""
        if getattr(shape, "is_document_type", False):
            return      # free-form JSON, such as the schema of a tool

        if shape.type_name == "structure":
            for name, member in value.items():
                self._check_enums(member, shape.members[name], f"{what}.{name}")
        elif shape.type_name == "list":
            for item in value:
                self._check_enums(item, shape.member, what)
        elif shape.type_name == "string" and shape.enum:
            assert value in shape.enum, f"{what}: '{value}' is not one of {shape.enum}"

    def __getattr__(self, method):
        operation_name = self._real.meta.method_to_api_mapping.get(method)

        if operation_name is None:
            raise AttributeError(method)

        operation = self._real.meta.service_model.operation_model(operation_name)

        def call(**parameters):
            self._check(parameters, operation.input_shape, f"call to {method}")
            self.calls.append((method, parameters))

            answer = self._answers[method]
            answer = answer(**parameters) if callable(answer) else answer

            if operation.output_shape is None:
                assert answer == {}, f"answer of {method}: the operation returns nothing"
            else:
                self._check(answer, operation.output_shape, f"answer of {method}")

            return answer

        return call

    def get_paginator(self, method):
        assert self._real.can_paginate(method), f"{method} cannot be paginated"
        client = self

        class OnePage:
            def paginate(self, **parameters):
                yield getattr(client, method)(**parameters)

        return OnePage()


class StandInSession:
    def __init__(self, **answers_by_service):
        self.clients = {
            service: StandInClient(service, answers) for service, answers in answers_by_service.items()
        }

    def client(self, service):
        return self.clients[service]


REFUSED = "Invalid parameters for GetAiAgent"


def _connect_answers(
        permissions=("Wisdom.View",),
        # Where a deployment of this sample attaches it: the ARN without a qualifier.
        entities_with_profile=(AGENT,),
        refused_entities=(),
        knowledge_base_integrated=True,
):
    def integrations(IntegrationType=None, **_):
        every = [
            {"IntegrationType": "WISDOM_ASSISTANT", "IntegrationArn": ASSISTANT_ARN},
            {"IntegrationType": "APPLICATION", "IntegrationArn": "arn:aws:app-integrations:us-east-1:111122223333:application/app-1"},
        ]

        if knowledge_base_integrated:
            every.append({"IntegrationType": "WISDOM_KNOWLEDGE_BASE", "IntegrationArn": KNOWLEDGE_BASE_ARN})

        return {"IntegrationAssociationSummaryList": [
            integration for integration in every if IntegrationType in (None, integration["IntegrationType"])
        ]}

    def profiles_of(EntityArn, **_):
        # Like Connect: an ARN with two qualifiers ("…:$LATEST:1") is refused.
        if EntityArn in refused_entities or EntityArn.rsplit("/", 1)[-1].count(":") > 1:
            raise ClientError({"Error": {"Code": "InvalidParameterException", "Message": REFUSED}}, "ListEntitySecurityProfiles")

        return {"SecurityProfiles": [{"Id": PROFILE_ID}] if EntityArn in entities_with_profile else []}

    return {
        "list_instances": {"InstanceSummaryList": [
            {"Id": INSTANCE_ID, "Arn": INSTANCE_ARN, "InstanceAlias": "agentic-connect-experience-0a1b2c3d",
             "CreatedTime": NOW},
            {"Id": "other", "Arn": "arn:other", "InstanceAlias": "something-else", "CreatedTime": NOW},
        ]},
        "list_integration_associations": integrations,
        "list_bots": {"LexBots": [{"LexV2Bot": {"AliasArn": "arn:aws:lex:us-east-1:111122223333:bot-alias/BOT1234567/ALIAS12345"}}]},
        "list_entity_security_profiles": profiles_of,
        "describe_security_profile": {"SecurityProfile": {"Id": PROFILE_ID, "SecurityProfileName": "OrdersAgentSP"}},
        "list_security_profile_permissions": {"Permissions": list(permissions)},
        "search_contacts": {"Contacts": [
            {"Id": CONTACT_ID, "Channel": "VOICE", "InitiationMethod": "INBOUND", "InitiationTimestamp": NOW},
        ]},
        "describe_contact": {"Contact": {
            "Id": CONTACT_ID,
            "InitiationTimestamp": NOW,
            "WisdomInfo": {
                "SessionArn": f"arn:aws:wisdom:us-east-1:111122223333:session/{ASSISTANT_ID}/{SESSION_ID}",
            },
        }},
        "list_contact_flows": {"ContactFlowSummaryList": [
            {"Id": "flow-1", "Name": "Default customer queue", "ContactFlowType": "CUSTOMER_QUEUE"},
        ]},
        "list_prompts": {"PromptSummaryList": [{"Id": "prompt-1", "Name": "CustomerQueue.wav"}]},
        "describe_contact_flow": {"ContactFlow": {"Id": "flow-1", "Name": "Default customer queue", "Content": "{}"}},
    }


SYSTEM_AGENT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
RETRIEVE_TOOL = "aws_service__qconnect_Retrieve"


def _qconnect_answers(tags=None, documents=3, search=None, spans=None, system_retrieve_tool=RETRIEVE_TOOL):
    tags = CONNECT_TAG if tags is None else tags

    def agents(origin=None, **_):
        mine = {
            "name": "OrdersAgent", "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN,
            "aiAgentId": AGENT_ID, "type": "ORCHESTRATION", "aiAgentArn": AGENT_ARN,
            "visibilityStatus": "SAVED", "origin": "CUSTOMER",
        }
        theirs = [
            dict(mine, name="SelfServiceOrchestrator", aiAgentId=SYSTEM_AGENT_ID, origin="SYSTEM"),
            dict(mine, name="SelfService", aiAgentId="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb", type="SELF_SERVICE", origin="SYSTEM"),
        ]

        return {"aiAgentSummaries": theirs if origin == "SYSTEM" else [mine]}

    def agent(aiAgentId, **_):
        system = aiAgentId == SYSTEM_AGENT_ID
        tool = {
            "toolName": "Retrieve",
            "toolType": "MODEL_CONTEXT_PROTOCOL",
            "toolId": system_retrieve_tool if system else RETRIEVE_TOOL,
        }

        if not system:
            tool["overrideInputValues"] = [{
                "jsonPath": "$.retrievalConfiguration.knowledgeSource.assistantAssociationIds",
                "value": {"constant": {"type": "JSON_STRING", "value": json.dumps([ASSOCIATION_ID])}},
            }]

        return {"aiAgent": {
            "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN,
            "aiAgentId": SYSTEM_AGENT_ID if system else AGENT_ID,
            # Asked for with a version, the service answers with the ARN of the
            # version; asked for without, with the ARN of "$LATEST".
            "aiAgentArn": AGENT + (aiAgentId[len(AGENT_ID):] or ":$LATEST"),
            "name": "SelfServiceOrchestrator" if system else "OrdersAgent", "type": "ORCHESTRATION",
            "visibilityStatus": "SAVED", "status": "ACTIVE",
            "configuration": {"orchestrationAIAgentConfiguration": {
                "orchestrationAIPromptId": "prompt:$LATEST",
                "toolConfigurations": [
                    {"toolName": "Complete", "toolType": "RETURN_TO_CONTROL"},
                    tool,
                ],
            }},
        }}

    return {
        "get_assistant": {"assistant": {
            "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN, "name": "assistant",
            "type": "AGENT", "status": "ACTIVE", "tags": CONNECT_TAG,
        }},
        "list_assistant_associations": {"assistantAssociationSummaries": [{
            "assistantAssociationId": ASSOCIATION_ID,
            "assistantAssociationArn": "arn:association",
            "assistantId": ASSISTANT_ID,
            "assistantArn": ASSISTANT_ARN,
            "associationType": "KNOWLEDGE_BASE",
            "associationData": {"knowledgeBaseAssociation": {"knowledgeBaseId": KNOWLEDGE_BASE_ID}},
        }]},
        "get_knowledge_base": {"knowledgeBase": {
            "knowledgeBaseId": KNOWLEDGE_BASE_ID, "knowledgeBaseArn": KNOWLEDGE_BASE_ARN,
            "name": "Articles", "knowledgeBaseType": "EXTERNAL", "status": "ACTIVE",
            "ingestionStatus": "SYNC_SUCCESS", "tags": tags,
        }},
        "list_contents": {"contentSummaries": [
            {
                "contentArn": f"arn:content-{number}", "contentId": f"content-{number}",
                "knowledgeBaseArn": KNOWLEDGE_BASE_ARN, "knowledgeBaseId": KNOWLEDGE_BASE_ID,
                "name": f"article-{number}", "revisionId": "1", "title": f"Article {number}",
                "contentType": "text/plain", "status": "ACTIVE", "metadata": {},
            }
            for number in range(documents)
        ]},
        "retrieve": search or {"results": [{
            "associationId": ASSOCIATION_ID, "sourceId": "content-0",
            "referenceType": "KNOWLEDGE_BASE", "contentText": "Restart the router.",
        }]},
        "list_ai_agents": agents,
        "get_ai_agent": agent,
        "list_ai_agent_versions": {"aiAgentVersionSummaries": [{
            "aiAgentSummary": {
                "name": "OrdersAgent", "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN,
                "aiAgentId": AGENT_ID, "type": "ORCHESTRATION", "aiAgentArn": VERSION_1_ARN,
                "visibilityStatus": "PUBLISHED",
            },
            "versionNumber": 1,
        }]},
        "list_spans": {"spans": spans or [{
            "spanId": "span-1", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
            "spanName": "Retrieve", "spanType": "INTERNAL", "startTimestamp": NOW, "endTimestamp": NOW,
            "status": "OK", "requestId": "request-1", "attributes": {"operationName": "execute_tool"},
        }]},
        "list_messages": {"messages": [{
            "value": {"text": {"value": "My charger is offline."}},
            "messageId": "message-1", "participant": "CUSTOMER", "timestamp": NOW,
        }]},
    }


def _logs_answers(flows_that_ran=("CustomerSupport",)):
    return {"filter_log_events": {"events": [
        {"message": json.dumps({
            "ContactId": CONTACT_ID, "ContactFlowName": flow, "ContactFlowModuleType": "PlayPrompt",
            "Timestamp": "2026-12-17T16:00:00.000Z", "Parameters": {"Text": "Hello"},
        })}
        for flow in flows_that_ran
    ]}}


ADMIN = {
    "type": "AssumedRole",
    "arn": "arn:aws:sts::111122223333:assumed-role/Admin/me",
    "accessKeyId": "ASIAEXAMPLE",
    "sessionContext": {"sessionIssuer": {"type": "Role", "userName": "Admin"}},
}


def _trail_event(name, minutes_ago, request, error=None, source="connect.amazonaws.com", identity=ADMIN, message=REFUSED):
    detail = {
        "eventName": name,
        "eventSource": source,
        "userIdentity": identity,
        "sourceIPAddress": "203.0.113.7",
        "requestParameters": request,
        "responseElements": None,
    }

    if error:
        # As Connect records a refusal: the reason is in the response.
        detail.update(errorCode=error, responseElements={"Message": message})

    return {
        "EventId": f"{name}-{minutes_ago}",
        "EventName": name,
        "EventSource": source,
        "EventTime": NOW - datetime.timedelta(minutes=minutes_ago),
        "CloudTrailEvent": json.dumps(detail),
    }


def _trail_answers(by_name=(), around_failure=()):
    """CloudTrail is asked two ways: for one kind of call over a day, and for
    every call in the seconds around a failed step."""
    def lookup(StartTime, EndTime, LookupAttributes=None, **_):
        if LookupAttributes is None:
            assert EndTime - StartTime < datetime.timedelta(minutes=5), "a short window around the failure"

            return {"Events": [event for event in around_failure if StartTime <= event["EventTime"] <= EndTime]}

        (attribute,) = LookupAttributes

        return {"Events": [
            event for event in by_name
            if event["EventName"] == attribute["AttributeValue"] and StartTime <= event["EventTime"] <= EndTime
        ]}

    return {"lookup_events": lookup}


# A version published, then the profile attached: the order of a new stack.
PUBLISHED_THEN_ATTACHED = (
    _trail_event("CreateAIAgentVersion", 30, {"assistantId": ASSISTANT_ID, "aiAgentId": AGENT_ID}),
    _trail_event("AssociateSecurityProfiles", 29, {"EntityArn": AGENT_ARN, "EntityType": "AI_AGENT"}),
)


BOT_ROLE = "Shared-LexBotRole"
CONNECT_LEX_ROLE = "AWSServiceRoleForLexV2Bots_AmazonConnect_111122223333"


# How a locale says that Deepgram transcribes the caller, as the Lex API gives it.
DEEPGRAM_EARS = {
    "speechModelPreference": "Deepgram",
    "speechModelConfig": {"deepgramConfig": {
        "apiTokenSecretArn": "arn:aws:secretsmanager:us-east-1:111122223333:secret:deepgram-AbCdEf",
        "modelId": "nova-3-general",
    }},
}


def _lex_answers(speech=None, statuses=None, failure=None):
    """``speech``: locale -> its speech recognition settings (none: the locale
    is as Lex creates it). ``statuses``: locale -> its build status."""
    speech, statuses = speech or {}, {"en_US": "Built", "es_ES": "Built", **(statuses or {})}

    def locale(botId, botVersion, localeId):
        described = {"botId": botId, "botVersion": botVersion, "localeId": localeId, "botLocaleStatus": statuses[localeId]}

        if localeId in speech:
            described["speechRecognitionSettings"] = speech[localeId]

        if failure and statuses[localeId] == "Failed":
            described["failureReasons"] = [failure]

        return described

    return {
        "describe_bot_alias": {"botId": "BOT1234567", "botAliasId": "ALIAS12345", "botAliasName": "Prod", "botVersion": "2"},
        "describe_bot_version": {
            "botId": "BOT1234567", "botName": "MyBot", "botVersion": "2",
            "roleArn": f"arn:aws:iam::111122223333:role/{BOT_ROLE}",
        },
        "list_bot_locales": {"botId": "BOT1234567", "botVersion": "2", "botLocaleSummaries": [
            {"localeId": locale_id, "botLocaleStatus": status} for locale_id, status in statuses.items()
        ]},
        "describe_bot_locale": locale,
    }


def _iam_answers(roles_that_exist=(BOT_ROLE, CONNECT_LEX_ROLE)):
    def must_exist(RoleName):
        if RoleName not in roles_that_exist:
            raise ClientError({"Error": {"Code": "NoSuchEntity", "Message": "no such role"}}, "ListAttachedRolePolicies")

    def attached(RoleName, **_):
        must_exist(RoleName)

        if RoleName == CONNECT_LEX_ROLE:
            return {"AttachedPolicies": [{"PolicyName": "AmazonLexV2BotPolicy", "PolicyArn": "arn:aws:iam::aws:policy/Lex"}]}

        return {"AttachedPolicies": []}

    def inline(RoleName, **_):
        must_exist(RoleName)

        return {"PolicyNames": ["DefaultPolicy"] if RoleName == BOT_ROLE else []}

    # As IAM sends a document: URL-encoded JSON.
    encoded = lambda statement: urllib.parse.quote(json.dumps({"Version": "2012-10-17", "Statement": [statement]}))

    return {
        "list_attached_role_policies": attached,
        "list_role_policies": inline,
        "get_policy": {"Policy": {"PolicyName": "AmazonLexV2BotPolicy", "DefaultVersionId": "v3"}},
        "get_policy_version": {"PolicyVersion": {"VersionId": "v3", "Document": encoded(
            {"Effect": "Allow", "Action": ["polly:SynthesizeSpeech"], "Resource": "*"}
        )}},
        "get_role_policy": {"RoleName": BOT_ROLE, "PolicyName": "DefaultPolicy", "PolicyDocument": encoded(
            {"Effect": "Allow", "Action": ["wisdom:SendMessage", "wisdom:GetNextMessage"], "Resource": "arn:session"}
        )},
    }


def _session(connect=None, qconnect=None, logs=None, trail=PUBLISHED_THEN_ATTACHED, around_failure=(), iam=None, lex=None):
    return StandInSession(
        connect=connect or _connect_answers(),
        qconnect=qconnect or _qconnect_answers(),
        logs=logs or _logs_answers(),
        cloudtrail=_trail_answers(trail, around_failure),
        iam=iam or _iam_answers(),
        **{"lexv2-models": lex or _lex_answers()},
    )


@pytest.fixture
def script():
    return load_handler("scripts/diagnose_call.py")


def _diagnose(script, tmp_path, session, *arguments):
    output = tmp_path / "diagnosis.json"
    report = script.diagnose(script.parse_arguments(["--output", str(output), *arguments]), session=session)

    return report, json.loads(output.read_text())


def test_a_healthy_deployment_has_no_findings(script, tmp_path, capsys):
    session = _session()

    report, written = _diagnose(script, tmp_path, session)

    assert report.findings == []
    assert written["findings"] == []
    assert written["contact"]["Id"] == CONTACT_ID
    assert "Nothing found by these checks." in capsys.readouterr().out


def test_it_only_reads(script, tmp_path):
    session = _session()

    _diagnose(script, tmp_path, session)

    reading = ("list_", "get_", "describe_", "search_", "filter_", "lookup_", "retrieve")

    for client in session.clients.values():
        for method, _ in client.calls:
            assert method.startswith(reading), f"{method} is not a read"


def test_it_picks_the_instance_of_the_sample_and_searches_the_agents_knowledge_base(script, tmp_path):
    session = _session()

    _diagnose(script, tmp_path, session, "--query", "reset my password")

    searches = [parameters for method, parameters in session.client("qconnect").calls if method == "retrieve"]

    assert searches == [{
        "assistantId": ASSISTANT_ID,
        "retrievalConfiguration": {"knowledgeSource": {"assistantAssociationIds": [ASSOCIATION_ID]}},
        "retrievalQuery": "reset my password",
    }]

    spans = [parameters for method, parameters in session.client("qconnect").calls if method == "list_spans"]

    assert spans == [{"assistantId": ASSISTANT_ID, "sessionId": SESSION_ID}]


def test_what_is_wrong_is_listed(script, tmp_path):
    failed_step = [{
        "spanId": "span-1", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
        "spanName": "Retrieve", "spanType": "INTERNAL", "startTimestamp": NOW, "endTimestamp": NOW,
        "status": "ERROR", "statusDescription": "AccessDeniedException", "requestId": "request-1",
        "attributes": {"operationName": "execute_tool", "errorType": "ACCESS_DENIED"},
    }]

    session = _session(
        connect=_connect_answers(permissions=()),
        qconnect=_qconnect_answers(
            tags={"auto-delete": "false"},
            documents=0,
            search={"results": [], "errors": [
                {"associationId": ASSOCIATION_ID, "code": "ACCESS_DENIED", "message": "no access"},
            ]},
            spans=failed_step,
        ),
        logs=_logs_answers(flows_that_ran=("CustomerSupport", "Default customer queue")),
    )

    report, _ = _diagnose(script, tmp_path, session)
    findings = "\n".join(report.findings)

    assert "holds no documents" in findings
    assert "ACCESS_DENIED: no access" in findings
    assert "lacks Wisdom.View" in findings
    assert "Step 'Retrieve' ended in ERROR: AccessDeniedException" in findings
    assert "'Default customer queue'" in findings


FAILED_TOOL = [{
    "spanId": "span-1", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
    "spanName": "execute_tool", "spanType": "CLIENT", "startTimestamp": NOW, "endTimestamp": NOW,
    "status": "ERROR", "requestId": "request-1",
    "statusDescription": "MCP client failure: MCP tool call for 'aws_service__qconnect_Retrieve' failed: "
                         "Target entity not found",
    "attributes": {
        "operationName": "execute_tool", "errorType": "tool_execution",
        "aiAgentVersion": 1, "aiAgentName": "OrdersAgent",
    },
}]


def _flow_log(*entries):
    return {"filter_log_events": {"events": [
        {"message": json.dumps({"ContactId": CONTACT_ID, "ContactFlowName": "FrontDesk", **entry})} for entry in entries
    ]}}


# As the flow log of a call had them: a voice the provider would not speak
# with. The greeting fails, and so does the error message, which is spoken
# with the same voice: the caller hears nothing and the call is hung up.
VOICE_REFUSED = {"ErrorCode": "BadRequest", "Message": "Flux models are not supported on the `/v1/speak` endpoint."}
GREETING = {
    "ContactFlowModuleType": "PlayPrompt", "Identifier": "c7eb84c7", "Timestamp": "2026-12-19T00:34:52.197Z",
    "Parameters": {"Text": "Thank you for calling.", "TextToSpeechType": "text", "Voice": "carmen", "Engine": "deepgram:flux"},
}


def test_a_block_of_the_flow_that_failed_is_reported_with_what_it_was_told(script, tmp_path, capsys):
    logs = _flow_log(
        GREETING,
        {"Results": "Error", "ContactFlowModuleType": "PlayPrompt", "Identifier": "c7eb84c7", "ErrorDetails": VOICE_REFUSED},
        {"Results": "Error", "ContactFlowModuleType": "PlayPrompt", "Identifier": "Play error message", "ErrorDetails": VOICE_REFUSED},
        {"ContactFlowModuleType": "Disconnect", "Identifier": "Disconnect", "Parameters": {}},
    )

    report, _ = _diagnose(script, tmp_path, _session(logs=logs))
    printed = capsys.readouterr().out

    assert report.findings == [
        "Block 'c7eb84c7' (PlayPrompt) of flow 'FrontDesk' failed: BadRequest: "
        "Flux models are not supported on the `/v1/speak` endpoint.",
        "Block 'Play error message' (PlayPrompt) of flow 'FrontDesk' failed: BadRequest: "
        "Flux models are not supported on the `/v1/speak` endpoint.",
    ]
    # The voice a block spoke with is shown, which is what to look at first.
    assert "Voice=carmen  Engine=deepgram:flux" in printed


def test_a_block_that_failed_without_saying_why_is_still_reported(script, tmp_path):
    logs = _flow_log({"Results": "Error", "ContactFlowModuleType": "GetUserInput", "Identifier": "Get customer input"})

    report, _ = _diagnose(script, tmp_path, _session(logs=logs))

    assert report.findings == [
        "Block 'Get customer input' (GetUserInput) of flow 'FrontDesk' failed: the flow log gives no reason",
    ]


def test_a_block_that_gave_a_result_is_not_a_failure(script, tmp_path):
    logs = _flow_log(
        GREETING,
        {"ContactFlowModuleType": "InvokeExternalResource", "Identifier": "Extract country code", "ExternalResults": {"country_code": "+34"}},
        {"ContactFlowModuleType": "EvaluateDataTableValues", "Identifier": "Load lang config", "ResultData": {"Result": "EXECUTION_RESULT"}},
    )

    report, _ = _diagnose(script, tmp_path, _session(logs=logs))

    assert report.findings == []


def _handed_over_step(number, name, agent, status="OK", description=None, **attributes):
    span = {
        "spanId": f"span-{number}", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
        "spanName": name, "spanType": "CLIENT", "startTimestamp": NOW + datetime.timedelta(seconds=number),
        "endTimestamp": NOW + datetime.timedelta(seconds=number), "status": status, "requestId": "request-1",
        "attributes": {"operationName": name, "aiAgentName": agent, **attributes},
    }

    if description:
        span["statusDescription"] = description

    return span


# The two ways a tool call failed in an account after one agent had handed the
# conversation to another, with the messages as the trace had them.
NO_TOKEN = (
    "Failed to get auth token for tool call 'aws_service__qconnect_Retrieve': GetAuthToken failed for account "
    "111122223333: could not obtain an authorization token for the AI agent. Check the AI agent's security profile "
    "configuration. (UserNotOnboardedException)"
)
NOT_ALLOWED = 'MCP tool "gateway_orders-0a1b2c3d__Orders___PLACE_ORDER" returned error: MCP error -32001: Tool is not allowed'


def test_a_conversation_that_was_handed_over_shows_who_did_each_step(script, tmp_path, capsys):
    spans = [
        _handed_over_step(1, "invoke_agent", "FrontDeskAgent"),
        _handed_over_step(2, "invoke_collaborator", "FrontDeskAgent", interactionMode="HANDOFF", targetAgentId=f"{AGENT_ID}:2"),
        _handed_over_step(3, "invoke_agent", "OrdersAgent"),
        _handed_over_step(4, "execute_tool", "OrdersAgent"),
        _handed_over_step(5, "return_to_agent", "OrdersAgent", returnReason="COMPLETE"),
    ]

    report, _ = _diagnose(script, tmp_path, _session(qconnect=_qconnect_answers(spans=spans)))
    printed = capsys.readouterr().out

    assert report.findings == []
    assert f"invoke_collaborator  invoke_collaborator  [FrontDeskAgent]  hands the conversation to {AGENT_ID}:2" in printed
    assert "execute_tool  execute_tool  [OrdersAgent]" in printed
    assert "the agent ended with: COMPLETE" in printed


def test_a_conversation_with_one_agent_does_not_name_it_on_every_step(script, tmp_path, capsys):
    spans = [_handed_over_step(1, "invoke_agent", "OrdersAgent"), _handed_over_step(2, "execute_tool", "OrdersAgent")]

    _diagnose(script, tmp_path, _session(qconnect=_qconnect_answers(spans=spans)))

    assert "[OrdersAgent]" not in capsys.readouterr().out


@pytest.mark.parametrize("description, error_type, missing", [
    (NO_TOKEN, "McpClientException", "has no security profile on the ARN of the version the hand-off names"),
    (NOT_ALLOWED, "ToolResultError", "the security profiles of the agent that handed the conversation over do not allow the tool"),
])
def test_a_tool_call_that_fails_after_a_handoff_is_explained(script, tmp_path, description, error_type, missing):
    spans = [
        _handed_over_step(1, "invoke_agent", "FrontDeskAgent"),
        _handed_over_step(2, "invoke_collaborator", "FrontDeskAgent", interactionMode="HANDOFF", targetAgentId=f"{AGENT_ID}:2"),
        _handed_over_step(3, "execute_tool", "OrdersAgent", status="ERROR", description=description, errorType=error_type),
    ]

    report, _ = _diagnose(script, tmp_path, _session(qconnect=_qconnect_answers(spans=spans)))
    findings = "\n".join(report.findings)

    assert f"Step 'execute_tool' ended in ERROR: {description}" in findings
    assert "when 'OrdersAgent' called a tool" in findings and missing in findings
    # Not the error of an agent that a contact flow calls and that has no profile at all.
    assert "Target entity not found" not in findings


def test_each_agent_version_is_asked_about_under_its_own_arn(script, tmp_path):
    """The ARN of version 1 is "…/<agent ID>:1". Adding the number to the ARN
    of the agent gives "…:$LATEST:1", which Connect refuses."""
    session = _session()

    report, written = _diagnose(script, tmp_path, session)

    (version,) = written["agents"][0]["versions"]

    assert version["number"] == 1
    assert version["arn"] == VERSION_1_ARN
    assert version["security_profiles"] == {VERSION_1_ARN: {"profiles": [], "error": None}}
    assert written["agents"][0]["last_saved_arn_profiles"] == {"profiles": [], "error": None}
    assert [profile["id"] for profile in written["agents"][0]["security_profiles"]] == [PROFILE_ID]
    assert report.findings == []

    asked = [
        parameters["EntityArn"]
        for method, parameters in session.client("connect").calls
        if method == "list_entity_security_profiles"
    ]

    # The ARN without a qualifier, where the profile counts; then the version and the agent as last saved.
    assert asked == [AGENT, VERSION_1_ARN, AGENT_ARN]


def test_a_profile_that_is_not_on_the_arn_without_a_qualifier_is_reported(script, tmp_path):
    """What was found in an account: with the profile on "…:$LATEST" and on
    version 1, the knowledge base search of every call failed; with the same
    profile on the ARN without a qualifier, it worked."""
    session = _session(
        connect=_connect_answers(entities_with_profile=(AGENT_ARN, VERSION_1_ARN)),
        qconnect=_qconnect_answers(spans=FAILED_TOOL),
    )

    report, _ = _diagnose(script, tmp_path, session)
    findings = "\n".join(report.findings)

    assert (
        "Agent 'OrdersAgent' has no security profile on its ARN without a qualifier, where Connect looks when the "
        "agent calls a tool: every tool call fails with \"Target entity not found\". "
        "The profile it has on …:$LATEST, …:1 is not found there."
    ) in findings
    assert (
        "\"Target entity not found\": Connect found no security profile for agent 'OrdersAgent' when it called the tool."
    ) in findings


def test_an_agent_without_any_security_profile_is_reported(script, tmp_path):
    session = _session(connect=_connect_answers(entities_with_profile=()))

    report, _ = _diagnose(script, tmp_path, session)
    (finding,) = report.findings

    assert finding == (
        "Agent 'OrdersAgent' has no security profile on its ARN without a qualifier, where Connect looks when the "
        "agent calls a tool: every tool call fails with \"Target entity not found\"."
    )


def test_a_profile_on_a_version_as_well_is_not_a_finding(script, tmp_path):
    """Seen in an account: with the profile on the ARN without a qualifier, the
    search worked whether or not the profile was on the other two as well."""
    session = _session(connect=_connect_answers(entities_with_profile=(AGENT, AGENT_ARN, VERSION_1_ARN)))

    report, _ = _diagnose(script, tmp_path, session)

    assert report.findings == []


def test_an_arn_connect_refuses_is_reported_as_unreadable_and_not_as_empty(script, tmp_path, capsys):
    session = _session(connect=_connect_answers(refused_entities=(VERSION_1_ARN,)))

    report, written = _diagnose(script, tmp_path, session)

    (version,) = written["agents"][0]["versions"]

    assert version["security_profiles"] == {VERSION_1_ARN: {"profiles": None, "error": REFUSED}}
    assert f"cannot be listed ({REFUSED})" in capsys.readouterr().out
    assert report.findings == []


def test_the_profile_of_the_agent_that_cannot_be_listed_is_not_reported_as_missing(script, tmp_path, capsys):
    session = _session(connect=_connect_answers(refused_entities=(AGENT,)))

    report, _ = _diagnose(script, tmp_path, session)
    (finding,) = report.findings

    # Refused is not the same as none: what is said is that it could not be read.
    assert finding.startswith("Could not list the agent's security profiles: ") and REFUSED in finding


def test_what_cloudtrail_recorded_is_shown_per_agent_without_who_asked(script, tmp_path, capsys):
    recorded = (
        _trail_event("CreateAIAgentVersion", 30, {"assistantId": ASSISTANT_ID, "aiAgentId": AGENT_ID}),
        _trail_event("AssociateSecurityProfiles", 29, {"EntityArn": AGENT_ARN, "EntityType": "AI_AGENT"}),
        # What the first attempt at attaching a profile to a version sent.
        _trail_event("AssociateSecurityProfiles", 5, {"EntityArn": f"{AGENT_ARN}:1"}, error="InvalidParameterException"),
        # Another agent's, which is not shown under this one.
        _trail_event("AssociateSecurityProfiles", 1, {"EntityArn": "arn:aws:wisdom:us-east-1:111122223333:ai-agent/a/b:$LATEST"}),
    )

    report, written = _diagnose(script, tmp_path, _session(trail=recorded))
    printed = capsys.readouterr().out

    assert report.findings == []
    assert f"FAILED InvalidParameterException: {REFUSED}" in printed
    assert "ai-agent/a/b" not in printed

    # What was asked and what came back are kept; who asked and from where are not.
    assert len(written["cloudtrail"]) == 4
    assert set(written["cloudtrail"][0]) == {"time", "name", "request", "response", "error", "error_message"}
    assert "ASIAEXAMPLE" not in json.dumps(written) and "203.0.113.7" not in json.dumps(written)


def test_whether_the_knowledge_base_is_integrated_with_the_instance_is_shown(script, tmp_path, capsys):
    _diagnose(script, tmp_path, _session())

    assert "knowledge base 'Articles' associated with the instance: yes; tagged AmazonConnectEnabled: yes" in capsys.readouterr().out

    session = _session(
        connect=_connect_answers(knowledge_base_integrated=False),
        qconnect=_qconnect_answers(tags={"auto-delete": "false"}),
    )

    _, written = _diagnose(script, tmp_path, session)
    printed = capsys.readouterr().out

    assert "knowledge base 'Articles' associated with the instance: NO; tagged AmazonConnectEnabled: NO" in printed
    assert [integration["IntegrationType"] for integration in written["integrations"]] == ["WISDOM_ASSISTANT", "APPLICATION"]


def test_what_aws_recorded_while_a_tool_call_failed_is_reported_with_who_was_refused(script, tmp_path):
    """The trace only has the agent's side of a failed tool call. If another
    service refused a call made for it, CloudTrail has which, and to whom."""
    connect_role = {
        "type": "AssumedRole",
        "arn": "arn:aws:sts::111122223333:assumed-role/AWSServiceRoleForAmazonConnect_abc/session",
        "accessKeyId": "ASIAEXAMPLE",
        "invokedBy": "connect.amazonaws.com",
    }
    around = (
        _trail_event("Decrypt", 0, {"encryptionContext": {}}, source="kms.amazonaws.com"),
        _trail_event(
            "Retrieve", 0, {"assistantId": ASSISTANT_ID}, error="AccessDenied", source="wisdom.amazonaws.com",
            identity=connect_role, message="not authorized to perform wisdom:Retrieve",
        ),
        # Long before the failure: not part of it.
        _trail_event("Retrieve", 60, {"assistantId": ASSISTANT_ID}, error="AccessDenied", source="wisdom.amazonaws.com"),
    )

    session = _session(qconnect=_qconnect_answers(spans=FAILED_TOOL), around_failure=around)

    report, written = _diagnose(script, tmp_path, session)
    findings = "\n".join(report.findings)

    assert ("wisdom.amazonaws.com refused Retrieve to connect.amazonaws.com: "
            "AccessDenied: not authorized to perform wisdom:Retrieve") in findings
    assert [event["name"] for event in written["cloudtrail_around_failure"]] == ["Decrypt", "Retrieve"]
    assert written["cloudtrail_around_failure"][0]["who"] == "Admin"
    assert "ASIAEXAMPLE" not in json.dumps(written) and "203.0.113.7" not in json.dumps(written)


def test_cloudtrail_is_not_searched_around_a_call_that_did_not_fail(script, tmp_path):
    session = _session()

    _, written = _diagnose(script, tmp_path, session)

    assert "cloudtrail_around_failure" not in written
    assert all("LookupAttributes" in parameters for _, parameters in session.client("cloudtrail").calls)


def test_the_role_callers_reach_the_bot_with_is_shown_with_what_it_may_do(script, tmp_path, capsys):
    session = _session()

    report, written = _diagnose(script, tmp_path, session)
    printed = capsys.readouterr().out

    # The version the alias points to, not the bot as last saved: a version keeps its role.
    assert ("describe_bot_version", {"botId": "BOT1234567", "botVersion": "2"}) in session.client("lexv2-models").calls
    assert f"runs as {BOT_ROLE}" in printed
    assert "[DefaultPolicy] Allow [\"wisdom:SendMessage\", \"wisdom:GetNextMessage\"] on arn:session" in printed
    assert f"Connect's own role for Lex bots: {CONNECT_LEX_ROLE}" in printed
    assert "[AmazonLexV2BotPolicy] Allow [\"polly:SynthesizeSpeech\"] on *" in printed
    assert set(written["bot_roles"]) == {BOT_ROLE, CONNECT_LEX_ROLE}
    assert report.findings == []


def test_who_transcribes_the_caller_is_read_from_the_bot_version_callers_reach(script, tmp_path, capsys):
    """Not from the bot as last saved: a version keeps the speech recognition
    it was published with, and the alias callers reach points at a version."""
    session = _session(lex=_lex_answers(speech={"es_ES": DEEPGRAM_EARS}))

    report, written = _diagnose(script, tmp_path, session)
    printed = capsys.readouterr().out
    asked = [parameters for method, parameters in session.client("lexv2-models").calls if method == "describe_bot_locale"]

    assert asked == [
        {"botId": "BOT1234567", "botVersion": "2", "localeId": "en_US"},
        {"botId": "BOT1234567", "botVersion": "2", "localeId": "es_ES"},
    ]
    assert "en_US: the caller is transcribed by the model Lex uses by default (Standard); the language is Built" in printed
    assert "es_ES: the caller is transcribed by Deepgram (nova-3-general); the language is Built" in printed
    assert written["speech_recognition"] == {
        "en_US": {"preference": None, "model": None, "status": "Built"},
        "es_ES": {"preference": "Deepgram", "model": "nova-3-general", "status": "Built"},
    }
    # Where the key is kept is nobody's business but the account's.
    assert "secretsmanager" not in json.dumps(written["speech_recognition"])
    assert report.findings == []


def test_a_language_of_the_bot_that_is_not_built_is_reported(script, tmp_path):
    lex = _lex_answers(statuses={"es_ES": "Failed"}, failure="The secret could not be read.")

    report, _ = _diagnose(script, tmp_path, _session(lex=lex))

    assert report.findings == [
        "Language es_ES of the bot version callers reach (2) is Failed, not Built: The secret could not be read.",
    ]


def test_a_role_that_does_not_exist_is_said_so(script, tmp_path, capsys):
    report, written = _diagnose(script, tmp_path, _session(iam=_iam_answers(roles_that_exist=(BOT_ROLE,))))

    assert f"Connect's own role for Lex bots: {CONNECT_LEX_ROLE}: NoSuchEntity" in capsys.readouterr().out
    assert written["bot_roles"][CONNECT_LEX_ROLE] is None
    assert report.findings == []


def test_how_a_knowledge_base_was_wired_is_read_from_every_deployment_cloudtrail_remembers(script, tmp_path, capsys):
    """A deployment that worked can be compared with one that does not: the
    order of the calls, and what Connect tagged by itself after them."""
    connect_itself = {"type": "AWSService", "invokedBy": "connect.amazonaws.com"}
    days = 24 * 60
    old_kb = "arn:aws:wisdom:us-east-1:111122223333:knowledge-base/old"

    history = (
        # Ten days ago: knowledge base attached, then the assistant given to the instance, then Connect tags both.
        _trail_event("CreateKnowledgeBase", 10 * days + 5, {"name": "Articles"}, source="qconnect.amazonaws.com"),
        _trail_event("CreateAssistantAssociation", 10 * days + 4, {"assistantId": "old"}, source="qconnect.amazonaws.com"),
        _trail_event("CreateIntegrationAssociation", 10 * days + 3, {"IntegrationType": "WISDOM_ASSISTANT"}),
        _trail_event("TagResource", 10 * days + 2, {"resourceArn": old_kb, "tags": {"AmazonConnectEnabled": "True"}},
                     source="qconnect.amazonaws.com", identity=connect_itself),
        # Not part of this: another kind of integration, a tag on something else, a tag at another time.
        _trail_event("CreateIntegrationAssociation", 10 * days + 3, {"IntegrationType": "APPLICATION"}),
        _trail_event("TagResource", 10 * days + 2, {"resourceArn": "arn:aws:lambda:us-east-1:111122223333:function:f"}),
        _trail_event("TagResource", 5 * days, {"resourceArn": old_kb, "tags": {"team": "x"}}, source="qconnect.amazonaws.com"),
        # Today: the assistant given to the instance before the knowledge base is attached, and no tag.
        _trail_event("CreateIntegrationAssociation", 200, {"IntegrationType": "WISDOM_ASSISTANT"}),
        _trail_event("CreateAssistantAssociation", 190, {"assistantId": ASSISTANT_ID}, source="qconnect.amazonaws.com"),
        *PUBLISHED_THEN_ATTACHED,
    )

    session = _session(trail=history)
    report, written = _diagnose(script, tmp_path, session)

    assert [(call["name"], call["who"]) for call in written["wiring_history"]] == [
        ("CreateKnowledgeBase", "Admin"),
        ("CreateAssistantAssociation", "Admin"),
        ("CreateIntegrationAssociation", "Admin"),
        ("TagResource", "connect.amazonaws.com"),
        ("CreateIntegrationAssociation", "Admin"),
        ("CreateAssistantAssociation", "Admin"),
    ]
    assert "TagResource  by connect.amazonaws.com" in capsys.readouterr().out
    assert report.findings == []

    # The tags are looked for around the wiring calls only, not over the whole ninety days.
    tag_lookups = [
        parameters["EndTime"] - parameters["StartTime"]
        for _, parameters in session.client("cloudtrail").calls
        if parameters.get("LookupAttributes") == [{"AttributeKey": "EventName", "AttributeValue": "TagResource"}]
    ]

    # One window for the old deployment, whose calls were minutes apart, and one for each of today's.
    assert len(tag_lookups) == 3
    assert all(window < datetime.timedelta(minutes=15) for window in tag_lookups)


def test_the_tools_of_the_agents_aws_ships_are_shown_next_to_ours(script, tmp_path, capsys):
    report, written = _diagnose(script, tmp_path, _session())
    printed = capsys.readouterr().out

    assert "SelfServiceOrchestrator" in printed
    assert f"tool Retrieve  [MODEL_CONTEXT_PROTOCOL]  {RETRIEVE_TOOL}" in printed
    # Only the orchestrators: the other system agents have no tools of this kind.
    assert [agent["name"] for agent in written["system_agents"]] == ["SelfServiceOrchestrator"]
    assert report.findings == []


def test_a_system_agent_that_is_listed_and_cannot_be_read_does_not_hide_the_others(script, tmp_path, capsys):
    """Seen in an account: one of the listed agents "does not exist"."""
    qconnect = _qconnect_answers()
    listed, read = qconnect["list_ai_agents"], qconnect["get_ai_agent"]
    ghost = "cccccccc-cccc-cccc-cccc-cccccccccccc"

    def agents(origin=None, **parameters):
        answer = listed(origin=origin, **parameters)

        if origin == "SYSTEM":
            answer["aiAgentSummaries"].insert(0, dict(answer["aiAgentSummaries"][0], name="Ghost", aiAgentId=ghost))

        return answer

    def agent(aiAgentId, **parameters):
        if aiAgentId == ghost:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "AI Agent does not exist."}}, "GetAIAgent")

        return read(aiAgentId=aiAgentId, **parameters)

    qconnect.update(list_ai_agents=agents, get_ai_agent=agent)

    report, written = _diagnose(script, tmp_path, _session(qconnect=qconnect))

    assert "Ghost: cannot be read (AI Agent does not exist.)" in capsys.readouterr().out
    assert [system["name"] for system in written["system_agents"]] == ["SelfServiceOrchestrator"]
    assert report.findings == []


def test_a_built_in_tool_id_that_aws_no_longer_uses_is_reported(script, tmp_path):
    """The ID of the knowledge base search was once read from an agent set up
    in the console. If AWS's own agents now call it something else, ours is stale."""
    session = _session(qconnect=_qconnect_answers(system_retrieve_tool="aws_service__qconnect_RetrieveV2"))

    report, _ = _diagnose(script, tmp_path, session)

    assert report.findings == [
        "Agent 'OrdersAgent' calls the built-in tool 'aws_service__qconnect_Retrieve', which none of the agents "
        "AWS ships uses. Theirs: ['aws_service__qconnect_RetrieveV2'].",
    ]


def test_a_check_that_fails_does_not_stop_the_others(script, tmp_path):
    qconnect = _qconnect_answers()
    del qconnect["list_spans"]  # as if the trace could not be read

    session = _session(qconnect=qconnect)

    report, written = _diagnose(script, tmp_path, session)

    assert any("read the agent's trace" in finding for finding in report.findings)
    assert written["messages"], "the conversation is still read"
    assert written["flow_log"], "the flow log is still read"
