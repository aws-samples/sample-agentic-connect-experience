"""Tests of ``scripts/try_agent.py``.

No AWS call is made. As in ``test_diagnose_call.py``, the stand-in clients
check every call and every answer against the API model that ships with boto3.
The requests are also compared with what Connect and the Lex bot send on a
real call, as CloudTrail recorded it.
"""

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


def _reply(text=None, tool=None, status="PROCESSING", token="next"):
    value = {"text": {"value": text}} if text else {"toolUseResult": {"toolUseId": "use-1", "toolName": tool, "toolResult": {}}}
    reply = {
        "type": "TEXT" if text else "TOOL_USE_RESULT",
        "response": {"value": value, "messageId": "message-1", "participant": "BOT", "timestamp": NOW},
        "requestMessageId": "request-1",
        "conversationState": {"status": status},
    }

    if token:
        reply["nextMessageToken"] = token

    return reply


def _tool_span(tool, status="OK", description=None, result="ten articles"):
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
    replies = [_reply("I cannot reach that information."), _reply(tool="ESCALATE", status="CLOSED", token=None)]
    spans = (INVOKED, _tool_span("Retrieve", "ERROR", failure), _tool_span("ESCALATE"))

    _, written = _try(script, tmp_path, _qconnect_answers(replies, spans=spans))
    printed = capsys.readouterr().out

    assert f"Retrieve: ERROR  {failure}" in printed
    assert "agent hands the call back with ESCALATE" in printed
    assert [step[:2] for step in written["latest/assistance"]["tools"]] == [["Retrieve", "ERROR"], ["ESCALATE", "OK"]]
    assert f"latest/assistance: Retrieve ERROR ({failure}); ESCALATE OK" in printed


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

        return {"spans": [INVOKED, _tool_span("Retrieve")] if len(attempts) == 3 else []}

    qconnect = _qconnect_answers([_reply("Done.", status="READY", token=None)])
    qconnect["list_spans"] = spans

    _, written = _try(script, tmp_path, qconnect)

    assert len(attempts) == 3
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
    replies = [_reply("I will transfer you."), _reply(tool="ESCALATE", status="CLOSED", token=None)]

    calls, written = _try(script, tmp_path, _qconnect_answers(replies), "I want a person", "Yes, restart it", "Thanks")

    assert len([1 for method, _ in calls if method == "send_message"]) == 1
    assert written["latest/assistance"]["said"] == ["I want a person"]
    assert written["latest/assistance"]["not_said"] == ["Yes, restart it", "Thanks"]
    # The trace of the one turn there was is there: it is not waited for a turn that was never run.
    assert len([1 for method, _ in calls if method == "list_spans"]) == 1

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

        return {"spans": first_turn + [_second(INVOKED), _tool_span("Reboot")] if len(attempts) == 3 else first_turn}

    qconnect = _qconnect_answers([_reply("Shall I?", status="READY", token=None), _reply("Done.", status="READY", token=None)])
    qconnect["list_spans"] = spans

    _, written = _try(script, tmp_path, qconnect, "It shows an error", "Yes")

    assert len(attempts) == 3
    assert [step[0] for step in written["latest/assistance"]["tools"]] == ["GetStatus", "Reboot"]


def test_one_sentence_and_what_a_contact_flow_does_are_the_defaults(script):
    """One run: every run is a conversation of its own, and a tool that changes
    something would change it once per run."""
    arguments = script.parse_arguments([])

    assert arguments.messages == [script.DEFAULT_MESSAGE]
    assert arguments.sessions == "assistance" and arguments.forms == "latest"
    assert script.parse_arguments(["one", "two"]).messages == ["one", "two"]
