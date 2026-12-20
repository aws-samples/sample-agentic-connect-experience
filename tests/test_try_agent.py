"""Tests of ``scripts/try_agent.py``.

No AWS call is made. As in ``test_diagnose_call.py``, the stand-in clients
check every call and every answer against the API model that ships with boto3.
The requests are also compared with what Connect and the Lex bot send on a
real call, as CloudTrail recorded it.
"""

import datetime
import json

import pytest
from botocore.exceptions import ClientError

from conftest import load_handler
from test_diagnose_call import (
    AGENT,
    AGENT_ID,
    ASSISTANT_ARN,
    ASSISTANT_ID,
    INSTANCE_ID,
    NOW,
    SESSION_ID,
    SYSTEM_AGENT_ID,
    StandInSession,
    _connect_answers,
)

SESSION_ARN = f"arn:aws:wisdom:us-east-1:111122223333:session/{ASSISTANT_ID}/{SESSION_ID}"


def _reply(text=None, tool=None, status="PROCESSING", token="next", said_at=NOW):
    value = {"text": {"value": text}} if text else {"toolUseResult": {"toolUseId": "use-1", "toolName": tool, "toolResult": {}}}
    reply = {
        "type": "TEXT" if text else "TOOL_USE_RESULT",
        "response": {"value": value, "messageId": "message-1", "participant": "BOT", "timestamp": said_at},
        "requestMessageId": "request-1",
        "conversationState": {"status": status},
    }

    if token:
        reply["nextMessageToken"] = token

    return reply


def _tool_span(tool, status="OK", description=None, result="ten articles", agent=None):
    span = {
        "spanId": f"span-{tool}", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
        "spanName": "execute_tool", "spanType": "CLIENT", "startTimestamp": NOW, "endTimestamp": NOW,
        "status": status, "requestId": "request-1",
        "attributes": {
            "operationName": "execute_tool",
            "inputMessages": [{"messageId": "m1", "participant": "BOT", "timestamp": NOW,
                               "values": [{"toolUse": {"toolUseId": "use-1", "name": tool, "arguments": {}}}]}],
            "outputMessages": [{"messageId": "m2", "participant": "BOT", "timestamp": NOW,
                                "values": [{"toolResult": {"toolUseId": "use-1", "values": [{"text": {"value": result}}]}}]}],
        },
    }

    if description:
        span["statusDescription"] = description

    if agent:
        span["attributes"]["aiAgentName"] = agent

    return span


INVOKED = {
    "spanId": "span-0", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID, "spanName": "invoke_agent",
    "spanType": "SERVER", "startTimestamp": NOW, "endTimestamp": NOW, "status": "OK", "requestId": "request-1",
    "attributes": {"operationName": "invoke_agent"},
}


def _qconnect_answers(replies, spans=(INVOKED,), versions=(1,), refused_agent_arns=()):
    queue = list(replies)

    def send(aiAgentId, **_):
        if aiAgentId in refused_agent_arns:
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "no such agent"}}, "SendMessage")

        return {"requestMessageId": "request-1", "nextMessageToken": "first"}

    return {
        "list_ai_agents": lambda origin=None, **_: {"aiAgentSummaries": [
            {"name": name, "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN, "aiAgentId": agent_id,
             "type": "ORCHESTRATION", "aiAgentArn": f"{AGENT.replace(AGENT_ID, agent_id)}:$LATEST",
             "visibilityStatus": "PUBLISHED", "origin": agent_origin}
            for name, agent_id, agent_origin in [
                ("OrdersAgent-0a1b2c3d", AGENT_ID, "CUSTOMER"),
                ("ReturnsAgent-0a1b2c3d", "99999999-9999-9999-9999-999999999999", "CUSTOMER"),
                ("SelfServiceOrchestratorChat", SYSTEM_AGENT_ID, "SYSTEM"),
            ]
            if agent_origin == origin
        ]},
        "list_ai_agent_versions": {"aiAgentVersionSummaries": [
            {"aiAgentSummary": {"name": "OrdersAgent-0a1b2c3d", "assistantId": ASSISTANT_ID, "assistantArn": ASSISTANT_ARN,
                                "aiAgentId": AGENT_ID, "type": "ORCHESTRATION", "aiAgentArn": f"{AGENT}:{number}",
                                "visibilityStatus": "PUBLISHED"},
             "versionNumber": number}
            for number in versions
        ]},
        "create_session": {"session": {"sessionArn": SESSION_ARN, "sessionId": SESSION_ID, "name": "try-agent"}},
        "update_session_data": {"sessionArn": SESSION_ARN, "sessionId": SESSION_ID, "namespace": "Custom", "data": []},
        "send_message": send,
        "get_next_message": lambda **_: queue.pop(0),
        "list_spans": {"spans": list(spans)},
    }


@pytest.fixture
def script(monkeypatch):
    module = load_handler("scripts/try_agent.py")
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)

    return module


def _try(script, tmp_path, qconnect, *arguments):
    session = StandInSession(connect=_connect_answers(), qconnect=qconnect)
    output = tmp_path / "try_agent.json"
    if "--sessions" not in arguments:
        arguments = ("--sessions", "assistance", *arguments)

    script.try_agent(script.parse_arguments(["--experience", "Orders", "--output", str(output), *arguments]), session=session)

    return session.client("qconnect").calls, json.loads(output.read_text())


def test_a_turn_is_run_the_way_a_call_runs_it(script, tmp_path, capsys):
    """What Connect sends to open the session and what the Lex bot sends for
    what the caller said, as CloudTrail recorded them on a real call."""
    replies = [_reply("Let me look that up."), _reply("Restart the router.", status="READY", token=None)]
    calls, _ = _try(script, tmp_path, _qconnect_answers(replies, spans=(INVOKED, _tool_span("Retrieve"))), "It is offline")
    made = {method: parameters for method, parameters in calls}

    assert made["create_session"]["assistantId"] == ASSISTANT_ID
    assert made["create_session"]["orchestratorConfigurationList"] == [
        {"aiAgentId": f"{AGENT}:$LATEST", "orchestratorUseCase": "Connect.AgentAssistance"},
    ]
    assert made["update_session_data"]["data"] == [
        {"key": "language_name", "value": {"stringValue": "Spanish"}},
        {"key": "customer_address", "value": {"stringValue": "+10000000000"}},
        # How the caller reached the agent: this deployment has no flow to read it from.
        {"key": "transferred", "value": {"stringValue": "(none)"}},
        {"key": "welcome_prompt", "value": {"stringValue": "(none)"}},
        {"key": "transfer_prompt", "value": {"stringValue": "(none)"}},
    ]

    sent = dict(made["send_message"])
    assert sent.pop("clientToken")
    assert sent == {
        "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID, "type": "TEXT",
        "message": {"value": {"text": {"value": "It is offline"}}},
        "aiAgentId": f"{AGENT}:$LATEST",
    }

    printed = capsys.readouterr().out

    assert "agent: Let me look that up." in printed and "agent: Restart the router." in printed
    assert "(conversation READY)" in printed
    assert "Retrieve: OK" in printed


def test_a_tool_that_failed_is_shown_with_its_error(script, tmp_path, capsys):
    failure = "MCP client failure: MCP tool call for 'aws_service__qconnect_Retrieve' failed: Target entity not found"
    replies = [_reply("I cannot reach that information."), _reply(tool="Escalate", status="CLOSED", token=None)]
    spans = (INVOKED, _tool_span("Retrieve", "ERROR", failure), _tool_span("Escalate"))

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans))
    printed = capsys.readouterr().out

    assert f"Retrieve: ERROR  {failure}" in printed
    assert "agent hands the call back with Escalate" in printed
    assert [step[:2] for step in written["latest/assistance"]["tools"]] == [["Retrieve", "ERROR"], ["Escalate", "OK"]]
    assert f"latest/assistance: Retrieve ERROR ({failure}); Escalate OK" in printed


def test_the_same_turn_can_be_run_under_each_way_of_naming_the_agent(script, tmp_path, capsys):
    replies = [_reply("Done.", status="READY", token=None)] * 3
    calls, written = _try(
        script, tmp_path, _qconnect_answers(replies, versions=(1, 2)), "--forms", "latest,version,unqualified",
    )

    assert [parameters["aiAgentId"] for method, parameters in calls if method == "send_message"] == [
        f"{AGENT}:$LATEST",
        f"{AGENT}:2",          # the latest published version
        AGENT,
    ]
    assert set(written) == {"latest/assistance", "version/assistance", "unqualified/assistance"}


def test_a_way_of_naming_the_agent_that_the_service_refuses_does_not_stop_the_others(script, tmp_path, capsys):
    replies = [_reply("Done.", status="READY", token=None)]
    qconnect = _qconnect_answers(replies, refused_agent_arns=(AGENT,))

    _, written = _try(script, tmp_path, qconnect, "--forms", "unqualified,latest")
    printed = capsys.readouterr().out

    assert "the turn could not be run" in printed and "no such agent" in printed
    assert "error" in written["unqualified/assistance"]
    assert "unqualified/assistance: could not be run: " in printed
    assert "agent: Done." in printed


def test_it_waits_for_the_trace(script, tmp_path):
    """The trace is written a few seconds after the turn."""
    attempts = []

    def spans(**_):
        attempts.append(1)

        return {"spans": [INVOKED, _tool_span("Retrieve")] if len(attempts) >= 3 else []}

    qconnect = _qconnect_answers([_reply("Done.", status="READY", token=None)])
    qconnect["list_spans"] = spans

    _, written = _try(script, tmp_path, qconnect)

    # Twice with nothing, once with the trace, and once more to see that it has stopped growing.
    assert len(attempts) == 4
    assert [step[0] for step in written["latest/assistance"]["tools"]] == ["Retrieve"]


def test_the_same_turn_can_be_run_with_the_session_set_up_in_each_way(script, tmp_path, capsys):
    """A contact flow registers the agent for agent assistance when it opens
    the session. Is that what a self-service agent needs?"""
    replies = [_reply("Done.", status="READY", token=None)] * 3
    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "--sessions", "assistance,self-service,plain")

    registered = [parameters.get("orchestratorConfigurationList") for method, parameters in calls if method == "create_session"]

    assert registered == [
        [{"aiAgentId": f"{AGENT}:$LATEST", "orchestratorUseCase": "Connect.AgentAssistance"}],
        [{"aiAgentId": f"{AGENT}:$LATEST", "orchestratorUseCase": "Connect.SelfService"}],
        None,
    ]
    # However the session was set up, the message names the agent, as the Lex bot does.
    assert {parameters["aiAgentId"] for method, parameters in calls if method == "send_message"} == {f"{AGENT}:$LATEST"}
    assert list(written) == ["latest/assistance", "latest/self-service", "latest/plain"]


def test_a_contact_can_be_put_behind_the_session(script, tmp_path, capsys):
    """Without a contact an agent cannot run a tool at all: seen in an account
    as "Cannot execute tool 'Retrieve': ContactARN not found in session."."""
    replies = [_reply("Done.", status="READY", token=None)] * 2
    instance = "arn:aws:connect:us-east-1:111122223333:instance/11111111-1111-1111-1111-111111111111"

    calls, _ = _try(script, tmp_path, _qconnect_answers(replies), "--contact", "last")
    (created,) = [parameters for method, parameters in calls if method == "create_session"]

    # The last voice contact of the instance, as the stand-in for Connect lists it.
    assert created["contactArn"] == f"{instance}/contact/66666666-6666-6666-6666-666666666666"

    calls, _ = _try(script, tmp_path, _qconnect_answers(replies), "--contact", "abc")
    (created,) = [parameters for method, parameters in calls if method == "create_session"]

    assert created["contactArn"] == f"{instance}/contact/abc"

    calls, _ = _try(script, tmp_path, _qconnect_answers(replies))
    (created,) = [parameters for method, parameters in calls if method == "create_session"]

    assert "contactArn" not in created


def _calls_of_today(*calls):
    """Connect with these calls, the latest first: (ID, channel, what made it)."""
    connect = _connect_answers()
    # How Connect marks a contact that one of its call tests placed, as seen in an account.
    marks = {"a call test": {"connect:ValidationTestType": {"ValueString": "EXPERIENCE_VALIDATION"}}, "a person": {}}
    connect["search_contacts"] = {"Contacts": [
        {"Id": contact_id, "Channel": channel, "InitiationMethod": "INBOUND", "InitiationTimestamp": NOW} for contact_id, channel, _ in calls]}
    connect["describe_contact"] = lambda ContactId, **_: {"Contact": {
        "Id": ContactId, "InitiationTimestamp": NOW,
        "SegmentAttributes": {"connect:Direction": {"ValueString": "INBOUND"}, **marks[{c[0]: c[2] for c in calls}[ContactId]]}}}

    return connect


def test_the_last_call_is_not_one_that_a_call_test_placed(script):
    """Behind a contact of a call test an agent cannot run a tool: seen in an
    account as "Tool execution unavailable during validation."."""
    session = StandInSession(connect=_calls_of_today(
        ("chat", "CHAT", "a person"), ("test-2", "VOICE", "a call test"), ("test-1", "VOICE", "a call test"),
        ("mine", "VOICE", "a person"), ("older", "VOICE", "a person"),
    ))
    connect = session.client("connect")

    assert script.last_call(connect, INSTANCE_ID) == "mine"
    # It reads each call until it finds one, and no further.
    assert [parameters["ContactId"] for method, parameters in connect.calls if method == "describe_contact"] == ["test-2", "test-1", "mine"]
    # The calls of the last day, the latest first.
    (search,) = [parameters for method, parameters in connect.calls if method == "search_contacts"]

    assert search["Sort"] == {"FieldName": "INITIATION_TIMESTAMP", "Order": "DESCENDING"}
    assert search["TimeRange"]["Type"] == "INITIATION_TIMESTAMP"
    assert search["TimeRange"]["EndTime"] - search["TimeRange"]["StartTime"] == datetime.timedelta(hours=24)


def test_a_search_that_says_what_placed_a_call_is_believed(script):
    connect = _calls_of_today(("test", "VOICE", "a call test"), ("mine", "VOICE", "a person"))
    connect["search_contacts"]["Contacts"][0]["SegmentAttributes"] = {"connect:ValidationTestType": {"ValueString": "FLOW_VALIDATION"}}
    client = StandInSession(connect=connect).client("connect")

    assert script.last_call(client, INSTANCE_ID) == "mine"
    assert [parameters["ContactId"] for method, parameters in client.calls if method == "describe_contact"] == ["mine"]


def test_with_only_calls_of_call_tests_there_is_no_call_to_put_behind_the_session(script):
    session = StandInSession(connect=_calls_of_today(("test", "VOICE", "a call test"), ("chat", "CHAT", "a person")))

    with pytest.raises(SystemExit, match="No call in the last 24 hours to put behind the session, other than the ones call tests placed"):
        script.last_call(session.client("connect"), INSTANCE_ID)


def test_any_agent_of_the_assistant_can_be_talked_to_by_name(script, tmp_path, capsys):
    """Also the ones AWS ships: if theirs can search the knowledge base and
    ours cannot, the difference is in how ours is set up."""
    replies = [_reply("Done.", status="READY", token=None)]
    calls, _ = _try(script, tmp_path, _qconnect_answers(replies), "--agent", "SelfServiceOrchestratorChat")

    (sent,) = [parameters["aiAgentId"] for method, parameters in calls if method == "send_message"]

    assert sent == f"{AGENT.replace(AGENT_ID, SYSTEM_AGENT_ID)}:$LATEST"
    assert "== SelfServiceOrchestratorChat, named as" in capsys.readouterr().out


def test_an_agent_name_that_does_not_exist_is_said_with_the_ones_that_do(script, tmp_path):
    with pytest.raises(SystemExit, match="No agent called 'Nobody'. Agents here: OrdersAgent-0a1b2c3d, ReturnsAgent-0a1b2c3d, SelfServiceOrchestratorChat"):
        session = StandInSession(connect=_connect_answers(), qconnect=_qconnect_answers([]))
        script.try_agent(script.parse_arguments(["--agent", "Nobody", "--output", str(tmp_path / "out.json")]), session=session)


def test_an_experience_that_does_not_exist_is_said_with_the_ones_that_do(script, tmp_path):
    with pytest.raises(SystemExit, match="No agent of an experience called 'Billing'. Agents here: OrdersAgent-0a1b2c3d, ReturnsAgent-0a1b2c3d"):
        session = StandInSession(connect=_connect_answers(), qconnect=_qconnect_answers([]))
        script.try_agent(script.parse_arguments(["--experience", "Billing", "--output", str(tmp_path / "out.json")]), session=session)


# --- A conversation of several sentences ------------------------------------------------------

def _second(span):
    """The same kind of step, in the next turn."""
    return dict(span, spanId=f"{span['spanId']}-2")


def test_several_sentences_are_one_conversation(script, tmp_path, capsys):
    """An agent that asks before it acts only acts in the next turn: the
    sentences go to the same session, one after the agent has answered the
    other, as the Lex bot sends what a caller says."""
    replies = [
        _reply("Shall I restart the charger?", status="READY", token=None),
        _reply("Restarting it now."), _reply("It is ready.", status="READY", token=None),
    ]
    spans = (INVOKED, _tool_span("GetStatus"), _second(INVOKED), _tool_span("Reboot"))

    calls, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans), "It shows an error", "Yes, restart it")
    sent = [parameters for method, parameters in calls if method == "send_message"]

    assert len([1 for method, _ in calls if method == "create_session"]) == 1
    assert [message["message"]["value"]["text"]["value"] for message in sent] == ["It shows an error", "Yes, restart it"]
    assert {message["sessionId"] for message in sent} == {SESSION_ID}
    assert {message["aiAgentId"] for message in sent} == {f"{AGENT}:$LATEST"}
    assert len({message["clientToken"] for message in sent}) == 2

    # The second sentence is said after the agent's answer to the first.
    order = [method for method, _ in calls if method in ("send_message", "get_next_message")]
    assert order == ["send_message", "get_next_message", "send_message", "get_next_message", "get_next_message"]

    printed = capsys.readouterr().out
    lines = [line.strip() for line in printed.splitlines() if line.strip().startswith(("you:", "agent:"))]

    assert lines == [
        "you: It shows an error", "agent: Shall I restart the charger?",
        "you: Yes, restart it", "agent: Restarting it now.", "agent: It is ready.",
    ]

    result = written["latest/assistance"]

    assert result["said"] == ["It shows an error", "Yes, restart it"] and result["not_said"] == []
    assert len(result["replies"]) == 3
    assert [step[0] for step in result["tools"]] == ["GetStatus", "Reboot"]
    assert "latest/assistance: GetStatus OK; Reboot OK" in printed


def test_nothing_more_is_said_once_the_agent_has_given_the_call_back(script, tmp_path, capsys):
    replies = [_reply("I will transfer you."), _reply(tool="Escalate", status="CLOSED", token=None)]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "I want a person", "Yes, restart it", "Thanks")

    assert len([1 for method, _ in calls if method == "send_message"]) == 1
    assert written["latest/assistance"]["said"] == ["I want a person"]
    assert written["latest/assistance"]["not_said"] == ["Yes, restart it", "Thanks"]
    # The trace of the one turn there was is there: it is read, read again to
    # see that it has stopped growing, and not waited for a turn that was never run.
    assert len([1 for method, _ in calls if method == "list_spans"]) == 2

    printed = capsys.readouterr().out

    assert "not said, the conversation was over: Yes, restart it" in printed
    assert "not said, the conversation was over: Thanks" in printed
    assert "you: Yes, restart it" not in printed


def test_nothing_more_is_said_when_the_agent_did_not_answer(script, tmp_path, capsys):
    def no_answer(**_):
        raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "GetNextMessage")

    qconnect = _qconnect_answers([])
    qconnect["get_next_message"] = no_answer

    calls, written = _try(script, tmp_path, qconnect, "It shows an error", "Yes, restart it")

    assert len([1 for method, _ in calls if method == "send_message"]) == 1
    assert written["latest/assistance"]["not_said"] == ["Yes, restart it"]
    assert "waiting for the agent failed" in capsys.readouterr().out


def test_nothing_more_is_said_when_the_agent_took_too_long(script, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(script, "TURN_SECONDS", -1)

    calls, written = _try(script, tmp_path, _qconnect_answers([]), "It shows an error", "Yes, restart it")

    assert len([1 for method, _ in calls if method == "send_message"]) == 1
    assert written["latest/assistance"]["replies"] == []
    assert written["latest/assistance"]["not_said"] == ["Yes, restart it"]
    assert "(no reply)" in capsys.readouterr().out


def test_a_sentence_the_service_refuses_ends_the_conversation_and_keeps_what_came_before(script, tmp_path, capsys):
    sent = []

    def send(**parameters):
        sent.append(parameters)

        if len(sent) == 2:
            raise ClientError({"Error": {"Code": "ValidationException", "Message": "the session is closed"}}, "SendMessage")

        return {"requestMessageId": "request-1", "nextMessageToken": "first"}

    qconnect = _qconnect_answers(
        [_reply("Shall I restart the charger?", status="READY", token=None)], spans=(INVOKED, _tool_span("GetStatus")),
    )
    qconnect["send_message"] = send

    _, written = _try(script, tmp_path, qconnect, "It shows an error", "Yes, restart it", "Thanks")
    printed = capsys.readouterr().out
    result = written["latest/assistance"]

    assert "!! it could not be said: " in printed and "the session is closed" in printed
    assert result["said"] == ["It shows an error"] and result["not_said"] == ["Thanks"]
    assert "agent: Shall I restart the charger?" in printed
    assert [step[0] for step in result["tools"]] == ["GetStatus"]


def test_it_waits_for_the_trace_of_every_turn(script, tmp_path):
    """The trace of the first turn is there while the second is still being written."""
    attempts = []

    def spans(**_):
        attempts.append(1)
        first_turn = [INVOKED, _tool_span("GetStatus")]

        return {"spans": first_turn + [_second(INVOKED), _tool_span("Reboot")] if len(attempts) >= 3 else first_turn}

    qconnect = _qconnect_answers([_reply("Shall I?", status="READY", token=None), _reply("Done.", status="READY", token=None)])
    qconnect["list_spans"] = spans

    _, written = _try(script, tmp_path, qconnect, "It shows an error", "Yes")

    assert len(attempts) == 4
    assert [step[0] for step in written["latest/assistance"]["tools"]] == ["GetStatus", "Reboot"]


# --- A conversation that one agent hands to another --------------------------------------------

FRONT, ORDERS = "FrontDeskAgent-0a1b2c3d", "OrdersAgent-0a1b2c3d"


def _turn(agent, number, started, parent=None):
    """An agent's turn, as the trace of a real conversation has it: a turn the
    caller started has no parent, a turn an agent started by handing the
    conversation over has the hand-off as its parent."""
    span = {
        "spanId": f"turn-{number}", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID, "spanName": "invoke_agent",
        "spanType": "SERVER", "startTimestamp": started, "endTimestamp": started, "status": "OK", "requestId": "request-1",
        "attributes": {"operationName": "invoke_agent", "aiAgentName": agent, "aiAgentInvoker": "CONNECT"},
    }

    if parent:
        span["parentSpanId"] = parent

    return span


def _model_call(agent, number, started, ended, *said):
    """A call of the model in an agent's turn, with what came out of it. As in
    an account, the messages have IDs of their own there: not the ones the
    replies have."""
    return {
        "spanId": f"model-{number}", "parentSpanId": f"turn-{number}", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
        "spanName": "inference", "spanType": "CLIENT", "startTimestamp": started, "endTimestamp": ended,
        "status": "OK", "requestId": "request-1",
        "attributes": {
            "operationName": "inference", "aiAgentName": agent,
            "outputMessages": [
                {"messageId": f"model-{number}-{index}", "participant": "BOT", "timestamp": started, "values": [{"text": {"value": text}}]}
                for index, text in enumerate(said)
            ],
        },
    }


def _handed_over(started):
    return {
        "spanId": "handoff-1", "parentSpanId": "turn-1", "assistantId": ASSISTANT_ID, "sessionId": SESSION_ID,
        "spanName": "invoke_collaborator", "spanType": "CLIENT", "startTimestamp": started, "endTimestamp": started,
        "status": "OK", "requestId": "request-1",
        "attributes": {"operationName": AGENT_ID, "aiAgentName": FRONT, "interactionMode": "HANDOFF", "targetAgentId": f"{AGENT_ID}:2"},
    }


def _at(seconds, span):
    """The same step, at that moment of the conversation."""
    moment = NOW + datetime.timedelta(seconds=seconds)

    return dict(span, startTimestamp=moment, endTimestamp=moment, spanId=f"{span['spanId']}-{seconds}")


def _handed_over_conversation():
    """The trace of a conversation of two turns, as one that was handed over
    looked in an account: the first agent's turn holds the hand-off and the
    other agent's first turn; the caller's next sentence goes straight to the
    other agent, which gives the conversation back, and the first agent ends it."""
    at = lambda seconds: NOW + datetime.timedelta(seconds=seconds)

    return [
        _turn(FRONT, 1, at(0)),
        dict(_handed_over(at(1))),
        _turn(ORDERS, 2, at(2), parent="handoff-1"),
        _at(3, _tool_span("PlaceOrder", agent=ORDERS)),
        _turn(ORDERS, 3, at(10)),
        _at(11, _tool_span("Complete", agent=ORDERS)),
        _turn(FRONT, 4, at(12)),
        _at(13, _tool_span("Complete", agent=FRONT)),
    ]


def _what_the_model_said():
    """The model calls of that conversation. As in an account, the call of
    the agent that hands over lasts for the whole turn and lists what the
    other agent said in it as well."""
    at = lambda seconds: NOW + datetime.timedelta(seconds=seconds)

    return [
        _model_call(FRONT, 1, at(0), at(5), "I will pass you to a colleague.", "Your pizza is ordered. Anything else?"),
        _model_call(ORDERS, 2, at(2), at(4), "Your pizza is ordered. Anything else?"),
        _model_call(ORDERS, 3, at(10), at(11), "Goodbye."),
        _model_call(FRONT, 4, at(12), at(13), "Goodbye."),
    ]


def test_a_conversation_that_is_handed_over_shows_who_answered_and_who_called_each_tool(script, tmp_path, capsys):
    replies = [
        _reply("I will pass you to a colleague."), _reply("Your pizza is ordered. Anything else?", status="READY", token=None),
        _reply("Goodbye."), _reply(tool="Complete", status="CLOSED", token=None),
    ]
    # Handed over in the wrong order, to see that it is put in order.
    spans = list(reversed(_handed_over_conversation()))

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans), "A pizza, please", "No, thanks")
    printed = capsys.readouterr().out
    result = written["latest/assistance"]

    assert result["answered_by"] == [FRONT, ORDERS, FRONT]
    assert f"who answered: {FRONT}, then {ORDERS}, then {FRONT}" in printed
    assert [(step[0], step[3]) for step in result["tools"]] == [("PlaceOrder", ORDERS), ("Complete", ORDERS), ("Complete", FRONT)]
    assert "tools the agents called:" in printed
    assert f"PlaceOrder ({ORDERS}): OK" in printed and f"Complete ({FRONT}): OK" in printed
    assert f"latest/assistance: {FRONT} → {ORDERS} → {FRONT}: PlaceOrder OK; Complete OK; Complete OK" in printed


def test_every_line_of_a_handed_over_conversation_is_shown_with_the_agent_that_said_it(script, tmp_path, capsys):
    """Which is how a second goodbye is seen: after the other agent has said
    goodbye and given the conversation back, the first one speaks again."""
    at = lambda seconds: NOW + datetime.timedelta(seconds=seconds)
    replies = [
        _reply("I will pass you to a colleague.", said_at=at(1)),
        _reply("Your pizza is ordered. Anything else?", said_at=at(3.5)), _reply("...", status="READY", token=None, said_at=at(5)),
        # A line reaches the caller a moment after the model call has ended.
        _reply("Goodbye.", said_at=at(11.01)), _reply("Goodbye.", said_at=at(12.5)),
        _reply("...", status="CLOSED", token=None, said_at=at(13)),
    ]
    spans = _handed_over_conversation() + _what_the_model_said()

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans), "A pizza, please", "No, thanks")
    printed = capsys.readouterr().out

    assert written["latest/assistance"]["said_by"] == [
        [FRONT, "I will pass you to a colleague."],
        [ORDERS, "Your pizza is ordered. Anything else?"],      # said in the first agent's turn, by the other one
        [ORDERS, "Goodbye."],
        [FRONT, "Goodbye."],                                     # the same words, a moment later: the second goodbye
    ]
    assert "who said what:" in printed
    assert f"     {ORDERS}: Goodbye.\n     {FRONT}: Goodbye." in printed


def test_a_line_the_trace_does_not_have_is_shown_without_an_agent(script, tmp_path, capsys):
    replies = [_reply("Hello."), _reply("...", status="CLOSED", token=None)]

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=_handed_over_conversation()), "Hello")

    assert written["latest/assistance"]["said_by"] == [["?", "Hello."]]


def test_a_conversation_with_one_agent_is_shown_as_before(script, tmp_path, capsys):
    replies = [_reply("Restart the router.", status="READY", token=None)]
    spans = (_turn(ORDERS, 1, NOW), _tool_span("Retrieve", agent=ORDERS))

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans), "It is offline")
    printed = capsys.readouterr().out

    assert written["latest/assistance"]["answered_by"] == [ORDERS]
    assert "who answered" not in printed and "who said what" not in printed
    assert "tools the agent called:" in printed and "     Retrieve: OK" in printed
    assert "latest/assistance: Retrieve OK" in printed


def test_the_trace_of_a_handed_over_conversation_is_read_until_it_stops_growing(script, tmp_path):
    """One thing the caller says makes several agent turns, so the trace has
    a turn for everything that was said long before it is whole."""
    whole = _handed_over_conversation()
    attempts = []

    def spans(**_):
        attempts.append(1)

        # The first turn, which already holds two agent turns, is all there is
        # for two reads. Then the second turn is there too.
        return {"spans": whole[:4] if len(attempts) <= 2 else whole}

    replies = [
        _reply("Anything else?", status="READY", token=None), _reply(tool="Complete", status="CLOSED", token=None),
    ]
    qconnect = _qconnect_answers(replies)
    qconnect["list_spans"] = spans

    _, written = _try(script, tmp_path, qconnect, "A pizza, please", "No, thanks")

    # Not whole after the two reads that were alike: only one of the two
    # things the caller said had been answered. Whole on the third, and read
    # once more to see that it has stopped growing.
    assert len(attempts) == 4
    assert [step[0] for step in written["latest/assistance"]["tools"]] == ["PlaceOrder", "Complete", "Complete"]
    assert written["latest/assistance"]["answered_by"] == [FRONT, ORDERS, FRONT]


# --- A caller who is transferred to another experience ---------------------------------------

RETURNS = AGENT.replace(AGENT_ID, "99999999-9999-9999-9999-999999999999")


def _gives_back(tool, reason="The customer wants to return a pizza.", last_words=None):
    """The reply that ends an agent's part of a conversation, as the service
    sends it (the shape of a real one): the tool and what was passed with it
    are session data, which the Lex bot hands to the contact flow."""
    # The real one has the type END_TEXT, which the API model of boto3 does not list.
    reply = _reply("...", status="CLOSED", token=None)
    reply["conversationState"]["reason"] = "SUCCESS"
    inputs = {"reason": reason, **({"last_words": last_words} if last_words is not None else {})}
    reply["conversationSessionData"] = [
        {"key": "Tool", "value": {"stringValue": tool}},
        {"key": "ToolUseId", "value": {"stringValue": "tooluse_1"}},
        {"key": "ToolInput", "value": {"stringValue": json.dumps(inputs)}},
        *({"key": name, "value": {"stringValue": value}} for name, value in inputs.items()),
    ]

    return reply


def test_the_last_words_an_agent_leaves_for_the_flow_are_shown(script, tmp_path, capsys):
    """On a call the flow says them. In the terminal they are what the caller would hear last."""
    replies = [_reply("It is on its way."), _gives_back("Complete", "The order was placed.", last_words="Gracias por llamar, hasta pronto.")]

    _try(script, tmp_path, _qconnect_answers(replies), "Thanks, that is all")
    printed = capsys.readouterr().out

    assert "agent gives the call back with Complete: The order was placed." in printed
    assert "the flow says: Gracias por llamar, hasta pronto." in printed and "no last words" not in printed


@pytest.mark.parametrize("last_words", [None, "   "])
def test_a_call_given_back_without_a_word_is_said(script, tmp_path, capsys, last_words):
    """Neither a message of the agent's own nor last words for the flow: the caller hears nothing."""
    replies = [_gives_back("Escalate", "The customer wants a person.", last_words=last_words)]

    _try(script, tmp_path, _qconnect_answers(replies), "I want a person")
    printed = capsys.readouterr().out

    assert "!! it gave the call back without a word: the caller hears nothing before the flow goes on" in printed and "the flow says" not in printed


def test_an_agent_that_says_its_last_words_itself_gave_the_call_back_with_a_word(script, tmp_path, capsys):
    """An agent whose prompt opens a spoken message: its tool takes no last words, and none are missing."""
    replies = [_reply("Le paso con una persona."), _gives_back("Escalate", "The customer wants a person.")]

    _try(script, tmp_path, _qconnect_answers(replies), "I want a person")
    printed = capsys.readouterr().out

    assert "agent: Le paso con una persona." in printed and "agent gives the call back with Escalate" in printed
    assert "without a word" not in printed and "the flow says" not in printed


def test_a_transfer_is_followed_to_the_agent_of_the_other_experience(script, tmp_path, capsys):
    """On a call the flow sends the caller to the other experience's flow,
    whose agent is then told what the caller says next, in the same session."""
    replies = [
        _reply("I am passing you to the returns team."), _gives_back("TransferToReturns"),
        _reply("Which pizza was it?", status="READY", token=None),
        _reply("It is on its way back.", status="READY", token=None),
    ]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "I got the wrong pizza", "Yes, please", "The margherita")
    sent = [(parameters["aiAgentId"], parameters["sessionId"]) for method, parameters in calls if method == "send_message"]

    assert sent == [(f"{AGENT}:$LATEST", SESSION_ID), (f"{RETURNS}:$LATEST", SESSION_ID), (f"{RETURNS}:$LATEST", SESSION_ID)]
    assert len([method for method, _ in calls if method == "create_session"]) == 1

    run = written["latest/assistance"]

    assert run["said"] == ["I got the wrong pizza", "Yes, please", "The margherita"] and run["not_said"] == []
    assert run["transfers"] == [["TransferToReturns", "ReturnsAgent-0a1b2c3d"]]

    printed = capsys.readouterr().out

    assert "agent gives the call back with TransferToReturns: The customer wants to return a pizza." in printed
    assert "the flow transfers the caller to ReturnsAgent-0a1b2c3d, whose flow greets them" in printed
    assert printed.index("the flow transfers the caller") < printed.index("you: Yes, please") < printed.index("agent: Which pizza was it?")


def test_a_transfer_after_the_last_sentence_is_still_shown(script, tmp_path, capsys):
    replies = [_reply("I am passing you to the returns team."), _gives_back("TransferToReturns")]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "I got the wrong pizza")
    printed = capsys.readouterr().out

    assert [parameters["aiAgentId"] for method, parameters in calls if method == "send_message"] == [f"{AGENT}:$LATEST"]
    assert written["latest/assistance"]["transfers"] == [["TransferToReturns", "ReturnsAgent-0a1b2c3d"]]
    assert "the flow transfers the caller to ReturnsAgent-0a1b2c3d" in printed and "(say one more sentence to talk to it)" in printed


def test_a_transfer_to_an_experience_that_is_not_there_is_said(script, tmp_path, capsys):
    """The flow would take its error branch: the tool is one it has no branch for."""
    replies = [_reply("I am passing you on."), _gives_back("TransferToNowhere")]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "I got the wrong pizza", "Yes, please")
    printed = capsys.readouterr().out

    assert "!! no agent of an experience for the tool TransferToNowhere" in printed
    assert written["latest/assistance"]["not_said"] == ["Yes, please"] and written["latest/assistance"]["transfers"] == []
    assert len([method for method, _ in calls if method == "send_message"]) == 1


def test_a_call_that_is_ended_or_escalated_is_not_a_transfer(script, tmp_path, capsys):
    replies = [_reply("Goodbye."), _gives_back("Complete", "The customer has what they need.")]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "Thanks, that is all", "Hello?")
    printed = capsys.readouterr().out

    assert "agent gives the call back with Complete: The customer has what they need." in printed
    assert "the flow transfers" not in printed and "not said, the conversation was over: Hello?" in printed
    assert written["latest/assistance"]["transfers"] == []
    # The agents are only listed to find the one that was asked for.
    assert len([method for method, _ in calls if method == "list_ai_agents"]) == 1


def test_transfer_tools_are_named_as_the_constructs_name_them(script):
    from connect_pattern.agents import transfer_tool_name

    session = StandInSession(connect=_connect_answers(), qconnect=_qconnect_answers([]))
    targets = script.transfer_targets(session.client("qconnect"), ASSISTANT_ID)

    # The agents of the deployment's experiences, by the tool that leads to
    # them; not the agents AWS ships.
    assert {tool: agent["name"] for tool, agent in targets.items()} == {
        transfer_tool_name("Orders"): "OrdersAgent-0a1b2c3d", transfer_tool_name("Returns"): "ReturnsAgent-0a1b2c3d",
    }
    assert script.TRANSFER_TOOL_PREFIX == "TransferTo" == transfer_tool_name("")


def test_the_tool_an_agent_gave_the_call_back_with_is_read_from_real_replies(script):
    """Replies saved from an account (only on the machine where this was written)."""
    from pathlib import Path

    saved = Path("/sessions/gracious-pensive-goldberga5ff91/mnt/uploads/583f00c3-988a-4d54-a0f6-fcca5ff14c47-try_agent_flow_handover.json")

    if not saved.exists():
        pytest.skip("no saved replies here")

    replies = json.loads(saved.read_text())["after the first agent gave the conversation back"]["replies"]
    tool, passed = script.gave_back_with(replies[:4])

    assert tool == "Escalate" and passed["reason"] == "El cliente solicita hablar con un agente humano."
    # The agent still has the conversation after its first answer.
    assert script.gave_back_with(replies[:2]) == (None, {})
    assert script.gave_back_with([]) == (None, {}) and script.gave_back_with([{"error": "x"}]) == (None, {})


# --- What the flow gives the agent -------------------------------------------------------------

FLOW_GIVES = {
    "language_name": "$.DataTables.LangConfig.language_name",
    "customer_address": "$.CustomerEndpoint.Address",
    "account_number": "$.Customer.AccountNumber",
    "customer_name": "$.Customer.FirstName",
    "plan": "$.Customer.Attributes.Plan",
}
ANA = {"ProfileId": "p-1", "PhoneNumber": "+34600000001", "FirstName": "Ana", "AccountNumber": "40123456", "Attributes": {"Plan": "home"}}


def _with_flows(script, tmp_path, replies, searches, *arguments, flows=("Orders", "Returns"), rows=None):
    """A run in a deployment whose experiences have a contact flow that sets
    ``FLOW_GIVES``. ``searches`` are the answers of the look-ups of the
    caller's profile, in order (a list of profiles, or an error). With
    ``rows``, the language table of each experience, each flow sets what
    every flow of the pattern sets instead."""
    flow = {"Actions": [
        {"Identifier": "Extract country code", "Type": "InvokeLambdaFunction", "Parameters": {
            "LambdaInvocationAttributes": {"supported_country_codes": "+1,+34", "fallback_country_code": "+1"}}},
        {"Identifier": "Update session data", "Type": "InvokeLambdaFunction", "Parameters": {
            "LambdaInvocationAttributes": {**FLOW_GIVES, "_variables": ",".join(FLOW_GIVES)}}},
    ]}
    connect = _connect_answers()
    connect["list_contact_flows"] = {"ContactFlowSummaryList": [
        {"Id": f"flow-{name}", "Name": name, "ContactFlowType": "CONTACT_FLOW"} for name in flows
    ]}
    connect["describe_contact_flow"] = {"ContactFlow": {"Id": "flow", "Content": json.dumps(flow)}}

    if rows is not None:
        # Each flow loads its language row from a table of its own, and sets what every flow of the pattern sets.
        def content_of(ContactFlowId, **_):
            experience = ContactFlowId[len("flow-"):]

            return {"ContactFlow": {"Id": ContactFlowId, "Content": json.dumps({"Actions": [
                {"Identifier": "Load lang config", "Type": "EvaluateDataTableValues", "Parameters": {"DataTableId": f"table-{experience}"}},
                {"Identifier": "Update session data", "Type": "InvokeLambdaFunction", "Parameters": {
                    "LambdaInvocationAttributes": {**script.DEFAULT_SESSION_DATA, "_variables": ",".join(script.DEFAULT_SESSION_DATA)}}},
            ]})}}

        def values_of(DataTableId, **_):
            table = rows[DataTableId[len("table-"):]]

            if isinstance(table, Exception):
                raise table

            # As the service lists a table: one value for each column of each row.
            return {"Values": [
                {"RecordId": f"record-{code}", "PrimaryValues": [{"AttributeName": "country_code", "Value": code}],
                 "AttributeName": column, "ValueType": "TEXT", "Value": value}
                for code, row in table.items() for column, value in row.items()
            ]}

        connect["describe_contact_flow"], connect["list_data_table_values"] = content_of, values_of

    searches = list(searches)

    def search(**_):
        answer = searches.pop(0)

        if isinstance(answer, Exception):
            raise answer

        return {"Items": answer}

    session = StandInSession(**{"connect": connect, "qconnect": _qconnect_answers(replies), "customer-profiles": {"search_profiles": search}})
    output = tmp_path / "try_agent.json"
    script.try_agent(script.parse_arguments(["--experience", "Orders", "--output", str(output), *arguments]), session=session)

    given = [
        {item["key"]: item["value"]["stringValue"] for item in parameters["data"]}
        for method, parameters in session.client("qconnect").calls if method == "update_session_data"
    ]

    return given, session, json.loads(output.read_text())


def test_the_agent_is_given_what_the_flow_of_its_experience_gives_it(script, tmp_path, capsys):
    """The variables are read from the deployed flow, and a variable that
    comes from the caller's customer profile gets what the profile of the
    number has: a number that has signed up is a customer here as on a call."""
    replies = [_reply("Hello Ana.", status="READY", token=None)]

    given, session, _ = _with_flows(script, tmp_path, replies, [[ANA]], "--caller", "+34600000001", "Hello")

    assert given == [{
        "language_name": "Spanish", "customer_address": "+34600000001",
        "account_number": "40123456", "customer_name": "Ana", "plan": "home",
    }]

    # One look-up, by the number, in the domain the pattern gives an instance.
    ((_, search),) = session.client("customer-profiles").calls

    assert search == {
        "DomainName": "amazon-connect-agentic-connect-experience-0a1b2c3d-domain", "KeyName": "_phone", "Values": ["+34600000001"],
    }
    assert "What the flow gives the agent: language_name=Spanish, customer_address=+34600000001, account_number=40123456" in capsys.readouterr().out


@pytest.mark.parametrize("found", [[], [ANA, dict(ANA, ProfileId="p-2")]])
def test_a_caller_without_one_profile_has_no_account(script, tmp_path, found):
    """No profile, or several: the flow's look-up keeps nothing, and the
    function that sets the session data writes "(none)"."""
    given, _, _ = _with_flows(script, tmp_path, [_reply("Hello.", status="READY", token=None)], [found], "Hello")

    assert given == [{
        "language_name": "Spanish", "customer_address": "+10000000000",
        "account_number": "(none)", "customer_name": "(none)", "plan": "(none)",
    }]


def test_a_profile_that_cannot_be_read_is_said_and_the_run_goes_on(script, tmp_path, capsys):
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "SearchProfiles")

    given, _, written = _with_flows(script, tmp_path, [_reply("Hello.", status="READY", token=None)], [refused], "Hello")

    assert given[0]["account_number"] == "(none)" and given[0]["customer_address"] == "+10000000000"
    assert "the caller's customer profile could not be read" in capsys.readouterr().out
    assert written["latest/assistance"]["said"] == ["Hello"]


def test_an_experience_without_a_flow_gets_what_every_flow_gives(script, tmp_path):
    given, session, _ = _with_flows(script, tmp_path, [_reply("Hello.", status="READY", token=None)], [], "Hello", flows=("Returns",))

    assert given == [{
        "language_name": "Spanish", "customer_address": "+10000000000",
        # How the caller reached the agent: there is no flow to read the lines it says from.
        "transferred": "(none)", "welcome_prompt": "(none)", "transfer_prompt": "(none)",
    }]
    assert session.client("customer-profiles").calls == []


ROWS = {
    "Orders": {
        "+1": {"language_name": "English", "welcome_prompt": "Welcome. What would you like to order?", "transfer_prompt": "You are through to orders."},
        "+34": {"language_name": "Spanish", "welcome_prompt": "Bienvenido. ¿Qué desea pedir?", "transfer_prompt": "Le atiende el equipo de pedidos."},
    },
    "Returns": {
        "+34": {"language_name": "Spanish", "welcome_prompt": "Bienvenido a devoluciones.", "transfer_prompt": "Le atiende devoluciones. ¿Qué desea devolver?"},
    },
}


def test_the_agent_is_told_how_the_caller_reached_it(script, tmp_path, capsys):
    """As its flow tells it: the line the flow says before the agent's turn,
    from the row of the caller's language, and whether the caller comes from
    another experience. The agent a caller is transferred to is told that
    they were, and what its own flow says to such a caller."""
    replies = [
        _reply("Le paso con devoluciones."), _gives_back("TransferToReturns"),
        _reply("Dígame qué desea devolver.", status="READY", token=None),
    ]

    given, session, _ = _with_flows(script, tmp_path, replies, [], "Quiero devolver una pizza", "Sí", rows=ROWS)

    assert given == [
        {"language_name": "Spanish", "customer_address": "+10000000000", "transferred": "(none)",
         "welcome_prompt": "Bienvenido. ¿Qué desea pedir?", "transfer_prompt": "Le atiende el equipo de pedidos."},
        {"language_name": "Spanish", "customer_address": "+10000000000", "transferred": "true",
         "welcome_prompt": "Bienvenido a devoluciones.", "transfer_prompt": "Le atiende devoluciones. ¿Qué desea devolver?"},
    ]
    # Each flow's own table is read, whole.
    read = [parameters for method, parameters in session.client("connect").calls if method == "list_data_table_values"]

    assert [(one["InstanceId"], one["DataTableId"]) for one in read] == [(INSTANCE_ID, "table-Orders"), (INSTANCE_ID, "table-Returns")]
    printed = capsys.readouterr().out
    assert "welcome_prompt=Bienvenido. ¿Qué desea pedir?" in printed and "transferred=true" in printed


def test_the_row_is_the_one_of_the_language_the_terminal_is_told(script, tmp_path):
    reply = [_reply("Hello.", status="READY", token=None)]
    given, _, _ = _with_flows(script, tmp_path, reply, [], "--language", "english", "Hello", rows=ROWS)

    assert (given[0]["language_name"], given[0]["welcome_prompt"]) == ("english", "Welcome. What would you like to order?")
    # A language the experience has no row for: the flow would have no such line to say.
    given, _, _ = _with_flows(script, tmp_path, reply, [], "--language", "French", "Bonjour", rows=ROWS)

    assert (given[0]["language_name"], given[0]["welcome_prompt"], given[0]["transfer_prompt"]) == ("French", "(none)", "(none)")


def test_a_language_table_that_cannot_be_read_is_said_and_the_run_goes_on(script, tmp_path, capsys):
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "ListDataTableValues")
    given, _, written = _with_flows(
        script, tmp_path, [_reply("Hello.", status="READY", token=None)], [], "Hello", rows={"Orders": refused, "Returns": {}})

    assert given == [{"language_name": "Spanish", "customer_address": "+10000000000", "transferred": "(none)",
                      "welcome_prompt": "(none)", "transfer_prompt": "(none)"}]
    assert "the language table of the flow could not be read" in capsys.readouterr().out
    assert written["latest/assistance"]["said"] == ["Hello"]


def test_a_transferred_caller_is_looked_up_again_by_the_flow_they_are_transferred_to(script, tmp_path, capsys):
    """A caller who signs up has no account when the call starts and has one
    when the next flow looks them up."""
    replies = [
        _reply("You are registered."), _gives_back("TransferToReturns"),
        _reply("How can we help you, Ana?", status="READY", token=None),
    ]

    given, session, _ = _with_flows(script, tmp_path, replies, [[], [ANA]], "--caller", "+34600000001", "I am Ana", "Hello")

    assert [values["account_number"] for values in given] == ["(none)", "40123456"]
    assert given[1]["customer_name"] == "Ana"

    calls = [method for method, _ in session.client("qconnect").calls]

    # Set again before the other agent is told anything.
    assert calls.index("update_session_data", calls.index("send_message")) < len(calls) - 1 - calls[::-1].index("send_message")
    assert "and gives its agent: language_name=Spanish, customer_address=+34600000001, account_number=40123456" in capsys.readouterr().out


def test_one_sentence_and_what_a_contact_flow_does_are_the_defaults(script):
    """One run: every run is a conversation of its own, and a tool that changes
    something would change it once per run."""
    arguments = script.parse_arguments([])

    assert arguments.messages == [script.DEFAULT_MESSAGE]
    assert arguments.sessions == "assistance" and arguments.forms == "latest"
    assert script.parse_arguments(["one", "two"]).messages == ["one", "two"]
