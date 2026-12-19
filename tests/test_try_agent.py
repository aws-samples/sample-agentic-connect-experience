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


def test_one_sentence_and_what_a_contact_flow_does_are_the_defaults(script):
    """One run: every run is a conversation of its own, and a tool that changes
    something would change it once per run."""
    arguments = script.parse_arguments([])

    assert arguments.messages == [script.DEFAULT_MESSAGE]
    assert arguments.sessions == "assistance" and arguments.forms == "latest"
    assert script.parse_arguments(["one", "two"]).messages == ["one", "two"]
