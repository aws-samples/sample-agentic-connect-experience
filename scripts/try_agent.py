#!/usr/bin/env python3
"""Talk to an AI agent of the deployment and see what it does, without a phone call.

    python scripts/try_agent.py --contact last "My charger does not connect to the internet"
    python scripts/try_agent.py --contact last --experience ChargerDoctor "My charger shows an error" "Yes, restart it"
    python scripts/try_agent.py --contact last --experience FrontDoor "My charger shows an error" "Yes, please" "Yes, restart it" "No, thanks"
    python scripts/try_agent.py --contact last --agent SelfServiceOrchestratorChat
    python scripts/try_agent.py --contact last --forms latest,version,unqualified "..."

It opens a session with the agent the way a contact flow does, sends each
sentence the way the Lex bot sends what a caller says, prints what the agent
answers, and then prints every tool the agent called with its result or its
error (from the agent's trace). A turn takes a few seconds.

Several sentences are one conversation: each is said once the agent has
answered the one before, as a caller would. That is how to reach a tool the
agent only uses after the caller agrees to something. What is left unsaid
when the agent ends the conversation is listed.

An agent can hand the conversation to another agent, which answers from then
on and gives it back when it is done. The agents that answered are then
listed in order, every tool is shown with the agent that called it, and
every line that was said with the agent that said it.

An agent can also transfer the caller to another experience. On a call the
contact flow does that: the agent gives the call back with a tool named
after the experience, and the flow sends the caller to that experience's
flow. Here the next sentence is said to that experience's agent, in the same
session, which is what its flow does once it has greeted the caller.

The agent is given what the contact flow of its experience would give it:
the session variables the deployed flow sets, with the values they would
have on a call from ``--caller``. A variable the flow reads from the
caller's customer profile gets the field of the profile that number has,
and reads "(none)" when the number has no profile, as on a call. A variable
the flow reads from its language row gets what the row of ``--language`` has:
the line the flow says to a caller before the agent's turn, for one. And an
agent the caller is transferred to is told so, as its flow would tell it. So
a number that has signed up is a customer here too:

    python scripts/try_agent.py --contact last --experience SignUp --caller +10000000009 "Hola" "Me llamo Ana García"
    python scripts/try_agent.py --contact last --experience FrontDoor --caller +10000000009 "Mi cargador muestra un error" "Sí, por favor"

``--forms`` runs the same conversation under each way of naming the agent:

- ``latest``: ``…/<agent ID>:$LATEST``, the ARN CloudFormation gives and the
  one the contact flows use;
- ``version``: ``…/<agent ID>:<number>``, the latest published version;
- ``unqualified``: ``…/<agent ID>``.

``--sessions`` runs it with the session set up in more than one way:

- ``assistance``: the agent registered for agent assistance, which is what
  the "Connect assistant" block of a contact flow does (the default);
- ``self-service``: the agent registered for self-service;
- ``plain``: no agent registered; it is only named when the message is sent.

Each form and each kind of session is a conversation of its own, and a tool
that changes something changes it every time.

``--agent`` talks to any agent of the assistant by its name, including the
ones AWS ships (``SelfServiceOrchestratorChat``…), which is a way to tell
"my agent is set up wrong" from "nothing can use this knowledge base".

``--contact`` puts a contact behind the session, as a call has one: the ID of
a contact, or ``last`` for the last call. Without a contact an agent cannot
run a tool at all ("ContactARN not found in session"); with a finished one it
can be seen how far a tool call gets. ``last`` leaves out the calls that call
tests placed (scripts/run_call_tests.py): behind one of those an agent cannot
run a tool either ("Tool execution unavailable during validation").

It creates a session and messages in the assistant, and nothing else.
"""

import argparse
import datetime
import json
import re
import sys
import time
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import diagnose_call as diagnosis

DEFAULT_MESSAGE = "My charger does not connect to the internet"

# How a session can be set up for an agent. "assistance" is what the contact
# flow's "Connect assistant" block does when it creates the session (seen in
# CloudTrail); the Lex bot then names the agent again with every message.
SESSIONS = {
    "assistance": "Connect.AgentAssistance",
    "self-service": "Connect.SelfService",
    "plain": None,
}

# How the tool that transfers a caller to an experience is named, and how the
# agent of an experience is named (connect_pattern/agents.py and experience.py).
TRANSFER_TOOL_PREFIX = "TransferTo"
AGENT_NAME = re.compile(r"^(?P<experience>.+)Agent-[0-9a-f]+$")

# What a flow sets as session data when it is not known: what every flow of
# the pattern sets (connect_pattern/contact_flows.py).
DEFAULT_SESSION_DATA = {
    "language_name": "$.DataTables.LangConfig.language_name",
    "customer_address": "$.CustomerEndpoint.Address",
    "transferred": "$.Attributes.transferred",
    "welcome_prompt": "$.DataTables.LangConfig.welcome_prompt",
    "transfer_prompt": "$.DataTables.LangConfig.transfer_prompt",
}
# Where a flow finds what its look-up of the caller in Customer Profiles
# found, and what a variable reads when the flow has no value for it.
PROFILE_NAMESPACE = "$.Customer."
NO_VALUE = "(none)"
# Where a flow finds the row of its language table that it loaded for the
# caller, and the attributes of the contact. A flow marks a contact as
# transferred before it sends the caller to the flow of another experience.
LANGUAGE_ROW_NAMESPACE = "$.DataTables."
ATTRIBUTE_NAMESPACE = "$.Attributes."
TRANSFERRED_ATTRIBUTE = "transferred"

# The input of a tool that gives the call back in which the agent writes its
# last words to the caller, for the flow to say (connect_pattern/contact_flows.py).
LAST_WORDS = "last_words"

# How Connect marks a contact that one of its call tests placed (Testing and
# simulation): a segment attribute of the contact. An agent cannot run a tool
# in a session that has such a contact behind it ("Tool execution unavailable
# during validation.").
CALL_TEST = "connect:ValidationTestType"

# How long the agent gets to finish its turn, and to write its trace.
TURN_SECONDS = 90
TRACE_ATTEMPTS = 10
SECONDS_BETWEEN_ATTEMPTS = 3


def agent_arns(qconnect, assistant_id, agent):
    """The ARN of the agent in each of its forms."""
    unqualified = diagnosis.unqualified(agent["aiAgentArn"])

    versions = [
        version["versionNumber"]
        for version in diagnosis.pages(
            qconnect, "list_ai_agent_versions", "aiAgentVersionSummaries",
            assistantId=assistant_id, aiAgentId=agent["aiAgentId"],
        )
    ]

    arns = {"latest": f"{unqualified}:$LATEST", "unqualified": unqualified}

    if versions:
        arns["version"] = f"{unqualified}:{max(versions)}"

    return arns


def find_agent(qconnect, assistant_id, experience, name=None):
    """The agent of an experience of this deployment, or with ``name`` any
    orchestration agent of the assistant, the ones AWS ships included."""
    agents = [
        agent
        for origin in (("CUSTOMER", "SYSTEM") if name else ("CUSTOMER",))
        for agent in diagnosis.pages(
            qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin=origin,
        )
        if agent.get("type") == "ORCHESTRATION"
    ]

    for agent in agents:
        if agent["name"] == name or (not name and agent["name"].startswith(f"{experience}Agent")):
            return agent

    wanted = f"agent called '{name}'" if name else f"agent of an experience called '{experience}'"

    sys.exit(f"No {wanted}. Agents here: {', '.join(sorted(agent['name'] for agent in agents)) or 'none'}.")


def voice_contacts(connect, instance_id, hours=24):
    """The voice contacts of the instance in the last hours, the latest first."""
    now = datetime.datetime.now(datetime.timezone.utc)

    for contact in diagnosis.pages(
        connect, "search_contacts", "Contacts",
        InstanceId=instance_id,
        TimeRange={"Type": "INITIATION_TIMESTAMP", "StartTime": now - datetime.timedelta(hours=hours), "EndTime": now},
        Sort={"FieldName": "INITIATION_TIMESTAMP", "Order": "DESCENDING"},
    ):
        if contact.get("Channel") == "VOICE":
            yield contact


def placed_by_a_call_test(connect, instance_id, contact):
    """Whether a contact that a search found is one a call test placed. What
    says so is on the contact itself: a search need not return it."""
    if CALL_TEST in (contact.get("SegmentAttributes") or {}):
        return True

    described = connect.describe_contact(InstanceId=instance_id, ContactId=contact["Id"])["Contact"]

    return CALL_TEST in (described.get("SegmentAttributes") or {})


def last_call(connect, instance_id, hours=24):
    """The ID of the last voice contact of the instance that a call test did
    not place: an agent cannot run a tool behind one of those."""
    for contact in voice_contacts(connect, instance_id, hours):
        if not placed_by_a_call_test(connect, instance_id, contact):
            return contact["Id"]

    sys.exit(
        f"No call in the last {hours} hours to put behind the session, other than the ones call tests placed. "
        "Call the number, or give --contact the ID of a call."
    )


def deployed_flow(connect, instance_id, experience):
    """The contact flow of an experience as it is deployed, or None."""
    flows = [
        flow for flow in diagnosis.pages(
            connect, "list_contact_flows", "ContactFlowSummaryList", InstanceId=instance_id, ContactFlowTypes=["CONTACT_FLOW"],
        )
        if flow.get("Name") == experience
    ]

    if not flows:
        return None

    return json.loads(connect.describe_contact_flow(InstanceId=instance_id, ContactFlowId=flows[0]["Id"])["ContactFlow"]["Content"])


def flow_session_data(content):
    """What a contact flow sets as session data: {variable: where the flow
    takes it from}. What every flow of the pattern sets when there is no
    flow, or it sets none."""
    for action in (content or {}).get("Actions", []):
        attributes = (action.get("Parameters") or {}).get("LambdaInvocationAttributes")

        # The block that calls the function that sets the session data.
        if action.get("Type") == "InvokeLambdaFunction" and action.get("Identifier") == "Update session data" \
                and isinstance(attributes, dict):
            # "_variables" is not a variable: the names of the others.
            return {name: reference for name, reference in attributes.items() if not name.startswith("_")}

    return dict(DEFAULT_SESSION_DATA)


def profile_of(session, instance, caller):
    """The customer profile a flow finds for a number: the one profile that
    has it. None when there is none, or several, or it cannot be read."""
    try:
        found = session.client("customer-profiles").search_profiles(
            DomainName=diagnosis.customer_profiles_domain(instance), KeyName="_phone", Values=[caller],
        ).get("Items", [])
    except (ClientError, BotoCoreError) as error:
        print(f"   !! the caller's customer profile could not be read: {error}")
        return None

    return found[0] if len(found) == 1 else None


def language_row(connect, instance_id, content, language):
    """The row of its language table that a flow loads for a caller who is
    spoken to in ``language``: {column: value}. Empty when the flow loads
    none, has no row in that language, or the table cannot be read.

    A flow picks the row by the country code of the caller's number. Here it
    is picked by the language, which is what the terminal is told."""
    tables = [
        action["Parameters"].get("DataTableId") for action in (content or {}).get("Actions", [])
        if action.get("Type") == "EvaluateDataTableValues" and isinstance(action.get("Parameters"), dict)
    ]

    if not tables or not tables[0]:
        return {}

    try:
        rows = {}

        for value in diagnosis.pages(connect, "list_data_table_values", "Values", InstanceId=instance_id, DataTableId=tables[0]):
            # A row is a record: one value for each of its columns.
            record = value.get("RecordId") or json.dumps(value.get("PrimaryValues"), sort_keys=True, default=str)
            rows.setdefault(record, {})[value["AttributeName"]] = value.get("Value")
    except (ClientError, BotoCoreError) as error:
        print(f"   !! the language table of the flow could not be read: {error}")
        return {}

    return next((row for row in rows.values() if (row.get("language_name") or "").lower() == language.lower()), {})


def session_values(session, instance, references, language, caller, row=None, transferred=False):
    """The session data a flow would set on a call from ``caller``: the value
    of every variable, as the function the flow calls writes them.

    ``row`` is the language row the flow would load. ``transferred`` says
    that the caller reaches the flow from another experience, which marks
    the contact before it sends the caller on."""
    profile, looked_up = None, False
    attributes = {TRANSFERRED_ATTRIBUTE: "true"} if transferred else {}
    values = {}

    for name, reference in references.items():
        value = None

        if reference == "$.CustomerEndpoint.Address":
            value = caller
        elif reference.startswith(LANGUAGE_ROW_NAMESPACE):
            column = reference.rsplit(".", 1)[-1]
            # The language is what the terminal was told, also when the row could not be read.
            value = language if column == "language_name" else (row or {}).get(column)
        elif reference.startswith(ATTRIBUTE_NAMESPACE):
            value = attributes.get(reference[len(ATTRIBUTE_NAMESPACE):])
        elif reference.startswith(PROFILE_NAMESPACE):
            if not looked_up:
                profile, looked_up = profile_of(session, instance, caller), True

            value = profile or {}

            for part in reference[len(PROFILE_NAMESPACE):].split("."):
                value = value.get(part) if isinstance(value, dict) else None

        values[name] = str(value).strip() if value not in (None, "") and str(value).strip() else NO_VALUE

    return values


def say(qconnect, assistant_id, agent_arn, message, session_data, session_use_case=None, use_case=None, contact_arn=None):
    """Open a session, send one message, and collect what comes back.
    Returns the session ID and the replies."""
    session = {"assistantId": assistant_id, "name": f"try-agent-{uuid.uuid4().hex[:12]}"}

    if contact_arn:
        session["contactArn"] = contact_arn

    if session_use_case:
        session["orchestratorConfigurationList"] = [{"aiAgentId": agent_arn, "orchestratorUseCase": session_use_case}]

    session_id = qconnect.create_session(**session)["session"]["sessionId"]

    # What the flow's Lambda function sets before the caller speaks.
    qconnect.update_session_data(
        assistantId=assistant_id,
        sessionId=session_id,
        namespace="Custom",
        data=[{"key": key, "value": {"stringValue": value}} for key, value in session_data.items()],
    )

    return session_id, say_next(qconnect, assistant_id, session_id, agent_arn, message, use_case)


def say_next(qconnect, assistant_id, session_id, agent_arn, message, use_case=None):
    """Say one thing in a session that is open, as the Lex bot does with
    everything a caller says, and collect what comes back."""
    request = {
        "assistantId": assistant_id,
        "sessionId": session_id,
        "type": "TEXT",
        "message": {"value": {"text": {"value": message}}},
        "aiAgentId": agent_arn,
        "clientToken": str(uuid.uuid4()),
    }

    if use_case:
        request["orchestratorUseCase"] = use_case

    token = qconnect.send_message(**request).get("nextMessageToken")
    replies, deadline = [], time.monotonic() + TURN_SECONDS

    while token and time.monotonic() < deadline:
        try:
            reply = qconnect.get_next_message(assistantId=assistant_id, sessionId=session_id, nextMessageToken=token)
        except ClientError as error:
            # What had come back so far is still worth seeing, and so is the trace.
            replies.append({"error": str(error)})
            break

        replies.append(reply)
        token = reply.get("nextMessageToken")

        # READY: the agent waits for the caller. CLOSED: it gave the call back to the flow.
        if (reply.get("conversationState") or {}).get("status") in ("READY", "CLOSED"):
            break

    return replies


def gave_back_with(replies):
    """The tool with which the agent gave the conversation back to the flow,
    and what it passed with it: (tool, {"reason": ...}). (None, {}) when the
    agent still has the conversation.

    The reply that closes a conversation carries them as session data. That
    is what the Lex bot hands to the contact flow as session attributes."""
    if not replies or "error" in replies[-1]:
        return None, {}

    data = {
        item.get("key"): (item.get("value") or {}).get("stringValue")
        for item in replies[-1].get("conversationSessionData") or []
    }

    return data.get("Tool"), data


def transfer_targets(qconnect, assistant_id):
    """The agent each transfer tool leads to: {tool: agent}."""
    targets = {}

    for agent in diagnosis.pages(
            qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin="CUSTOMER",
    ):
        named = AGENT_NAME.match(agent.get("name", ""))

        if named and agent.get("type") == "ORCHESTRATION":
            experience = re.sub(r"[^A-Za-z0-9]", "", named["experience"])
            targets[(TRANSFER_TOOL_PREFIX + experience)[:64]] = agent

    return targets


def is_over(replies):
    """Is there no point in saying more? Only an agent that waits for the
    caller can be told more: not one that gave the call back to the flow, and
    not one that did not answer."""
    return not replies or (replies[-1].get("conversationState") or {}).get("status") != "READY"


def read_trace(qconnect, assistant_id, session_id, turns=1):
    """The trace of the session, in order, once it is whole.

    It is written a few seconds after each turn. It is whole when it has an
    agent turn for everything that was said and has stopped growing: an agent
    that hands the conversation over makes several turns out of one thing the
    caller says.
    """
    spans, before = [], -1

    for attempt in range(TRACE_ATTEMPTS):
        spans = list(diagnosis.pages(qconnect, "list_spans", "spans", assistantId=assistant_id, sessionId=session_id))

        # A turn the caller started has no parent; one that an agent started
        # by handing the conversation over has.
        answered = sum(span.get("spanName") == "invoke_agent" and not span.get("parentSpanId") for span in spans)

        if answered >= turns and len(spans) == before:
            break

        before = len(spans)

        if attempt < TRACE_ATTEMPTS - 1:
            time.sleep(SECONDS_BETWEEN_ATTEMPTS)

    return sorted(spans, key=lambda span: span.get("startTimestamp") or diagnosis.EARLIEST)


def who_answered(spans):
    """The agents that took a turn, in order. More than one means that the
    conversation was handed over."""
    agents = []

    for span in spans:
        name = span.get("attributes", {}).get("aiAgentName")

        if span.get("spanName") == "invoke_agent" and name and agents[-1:] != [name]:
            agents.append(name)

    return agents


# A line reaches the caller a moment after the model call it came out of has ended.
SAID_WITHIN = datetime.timedelta(seconds=2)


def lines_said(replies, spans):
    """What was said in the conversation, in order: (agent, text).

    A reply does not say which agent it is from; the trace does. Each call of
    the model lists what came out of it, and a line is from the call that
    lists it and was running when the line was said. The call of an agent
    that hands the conversation over runs for the whole turn and also lists
    what the other agent said in it, so of two calls the one that started
    last counts.
    """
    calls = []      # (started, ended, agent, what it said), in the order they started

    for span in spans:
        attributes = span.get("attributes", {})

        if span.get("spanName") == "inference" and attributes.get("aiAgentName"):
            calls.append((span.get("startTimestamp"), span.get("endTimestamp"), attributes["aiAgentName"], {
                value["text"].get("value")
                for message in attributes.get("outputMessages") or [] for value in message.get("values", []) if "text" in value
            }))

    def running(started, ended, moment):
        try:
            return started <= moment <= ended + SAID_WITHIN
        except TypeError:       # a time is missing
            return False

    lines = []

    for reply in replies:
        response = reply.get("response") or {}
        text = ((response.get("value") or {}).get("text") or {}).get("value")

        # "..." closes a turn; nobody says it.
        if not text or not text.strip(". "):
            continue

        listed = [call for call in calls if text in call[3]]
        then = [call for call in listed if running(call[0], call[1], response.get("timestamp"))]

        lines.append(((then or listed or [(None, None, "?")])[-1][2], text))

    return lines


def tool_steps(spans):
    """Every tool that was called in the session: (tool, status, result or
    error, the agent that called it)."""
    steps = []

    for span in spans:
        if span.get("spanName") != "execute_tool":
            continue

        attributes = span.get("attributes", {})
        values = lambda key: [value for message in attributes.get(key) or [] for value in message.get("values", [])]
        tool = next((value["toolUse"].get("name") for value in values("inputMessages") if "toolUse" in value), "?")
        result = next((value["toolResult"] for value in values("outputMessages") if "toolResult" in value), None)

        steps.append((
            tool, span.get("status"), span.get("statusDescription") or diagnosis.short(result, 240),
            attributes.get("aiAgentName"),
        ))

    return steps


def _spoken(reply):
    """What a reply has the caller hear, if anything: a turn ends with a
    reply that is three dots, which nobody hears."""
    text = ((((reply.get("response") or {}).get("value") or {}).get("text") or {}).get("value") or "")

    return text.strip(". \n")


def print_turn(replies):
    for reply in replies:
        value = (reply.get("response") or {}).get("value") or {}

        if "error" in reply:
            print(f"   !! waiting for the agent failed: {reply['error']}")
        elif "text" in value:
            print(f"   agent: {value['text'].get('value', '')}")
        elif "toolUseResult" in value:
            tool = value["toolUseResult"]
            print(f"   agent hands the call back with {tool.get('toolName')}: {diagnosis.short(tool.get('toolResult'), 200)}")

    if replies and "error" not in replies[-1]:
        state = replies[-1].get("conversationState") or {}
        tool, passed = gave_back_with(replies)

        if tool:
            print(f"   agent gives the call back with {tool}: {diagnosis.short(passed.get('reason') or '', 200)}")

            # What the agent leaves for the flow to say as the last thing the caller hears.
            if (passed.get(LAST_WORDS) or "").strip():
                print(f"   the flow says: {diagnosis.short(passed[LAST_WORDS], 300)}")
            elif not any(_spoken(reply) for reply in replies):
                print("   !! it gave the call back without a word: the caller hears nothing before the flow goes on")

        print(f"   (conversation {state.get('status', '?')}{', ' + state['reason'] if state.get('reason') else ''})")
    elif not replies:
        print("   (no reply)")


def try_agent(arguments, session=None):
    session = session or boto3.Session(region_name=arguments.region)
    connect = session.client("connect")
    qconnect = session.client("qconnect")

    report = diagnosis.Report()
    instance = diagnosis.find_instance(report, connect, arguments.instance)

    assistants = list(diagnosis.pages(
        connect, "list_integration_associations", "IntegrationAssociationSummaryList",
        InstanceId=instance["Id"], IntegrationType="WISDOM_ASSISTANT",
    ))

    if not assistants:
        sys.exit("The instance has no assistant.")

    assistant_id = diagnosis.last_part(assistants[0]["IntegrationArn"])
    agent = find_agent(qconnect, assistant_id, arguments.experience, arguments.agent)
    arns = agent_arns(qconnect, assistant_id, agent)

    def given_by_the_flow_of(experience, transferred=False):
        """What the flow of an experience would give its agent on this call,
        to a caller who called it or one another experience transferred."""
        content = deployed_flow(connect, instance["Id"], experience) if experience else None
        row = language_row(connect, instance["Id"], content, arguments.language)

        return session_values(session, instance, flow_session_data(content), arguments.language, arguments.caller, row, transferred)

    session_data = given_by_the_flow_of(None if arguments.agent else arguments.experience)
    print(f"\nWhat the flow gives the agent: {', '.join(f'{name}={value}' for name, value in session_data.items())}")
    results = {}
    contact_arn = None

    if arguments.contact:
        contact_id = last_call(connect, instance["Id"]) if arguments.contact == "last" else arguments.contact
        contact_arn = f"{instance['Arn']}/contact/{contact_id}"
        print(f"\nContact behind the session: {contact_id}")

    for form in arguments.forms.split(","):
        for kind in arguments.sessions.split(","):
            if form not in arns or kind not in SESSIONS:
                print(f"\n== no '{form}' form or '{kind}' session (forms: {', '.join(arns)}; sessions: {', '.join(SESSIONS)})")
                continue

            run = f"{form}/{kind}"
            first, *rest = arguments.messages
            print(f"\n== {agent['name']}, named as …{arns[form][-44:]}, session: {kind}")
            print(f"   you: {first}")

            try:
                session_id, replies = say(
                    qconnect, assistant_id, arns[form], first, session_data,
                    session_use_case=SESSIONS[kind], use_case=arguments.use_case, contact_arn=contact_arn,
                )
            except ClientError as error:
                print(f"   !! the turn could not be run: {error}")
                results[run] = {"error": str(error)}
                continue

            print_turn(replies)
            said, unsaid, every_reply = [first], [], list(replies)
            speaking_to, transfers = arns[form], []

            def transferred_to():
                """The agent the flow would send the caller to now, if the
                agent that was speaking gave the call back to transfer them."""
                tool, _ = gave_back_with(replies)

                if not tool or not tool.startswith(TRANSFER_TOOL_PREFIX):
                    return None

                target = transfer_targets(qconnect, assistant_id).get(tool)

                if target:
                    transfers.append((tool, target["name"]))
                    print(f"   the flow transfers the caller to {target['name']}, whose flow greets them")

                    # That flow looks the caller up again and sets its own
                    # session data: a caller who has just signed up is known,
                    # and the agent is told that the caller was transferred
                    # and what its flow says to such a caller.
                    theirs = given_by_the_flow_of(AGENT_NAME.match(target["name"])["experience"], transferred=True)

                    if theirs != session_data:
                        print(f"   and gives its agent: {', '.join(f'{name}={value}' for name, value in theirs.items())}")

                    qconnect.update_session_data(
                        assistantId=assistant_id, sessionId=session_id, namespace="Custom",
                        data=[{"key": key, "value": {"stringValue": value}} for key, value in theirs.items()],
                    )
                else:
                    print(f"   !! no agent of an experience for the tool {tool}: the flow would fail here")

                return target

            for message in rest:
                target = transferred_to()

                if target:
                    speaking_to = agent_arns(qconnect, assistant_id, target)["latest"]
                elif is_over(replies):
                    unsaid.append(message)
                    continue

                print(f"   you: {message}")

                try:
                    replies = say_next(qconnect, assistant_id, session_id, speaking_to, message, arguments.use_case)
                except ClientError as error:
                    print(f"   !! it could not be said: {error}")
                    replies = [{"error": str(error)}]
                    every_reply.extend(replies)
                    continue

                said.append(message)
                print_turn(replies)
                every_reply.extend(replies)

            # A transfer after the last sentence: nothing more to say to the
            # other agent, but that the caller is sent on is worth seeing.
            if not unsaid and transferred_to():
                print("   (say one more sentence to talk to it)")

            for message in unsaid:
                print(f"   not said, the conversation was over: {message}")

            spans = read_trace(qconnect, assistant_id, session_id, turns=len(said))
            steps, agents, lines = tool_steps(spans), who_answered(spans), lines_said(every_reply, spans)
            results[run] = {
                "session": session_id, "said": said, "not_said": unsaid, "transfers": transfers,
                "replies": every_reply, "answered_by": agents, "said_by": lines, "tools": steps, "spans": spans,
            }

            handed_over = len(agents) > 1

            if handed_over:
                print(f"   who answered: {', then '.join(agents)}")
                print("   who said what:")

                for agent, text in lines:
                    print(f"     {agent}: {text}")

            if not steps:
                print("   no tool was called (or the trace is not there yet)")
            else:
                print("   tools the agents called:" if handed_over else "   tools the agent called:")

            for tool, status, detail, agent in steps:
                print(f"     {tool}{' (' + str(agent) + ')' if handed_over else ''}: {status}  {detail}")

    print("\n== In short")

    for run, result in results.items():
        tools = "; ".join(
            f"{tool} {status}" + (f" ({detail})" if status != "OK" else "")
            for tool, status, detail, _ in result.get("tools", [])
        ) or "no tool called"
        agents = result.get("answered_by", [])
        handed_over = f"{' → '.join(agents)}: " if len(agents) > 1 else ""
        print(f"   {run}: {'could not be run: ' + result['error'] if 'error' in result else handed_over + tools}")

    with open(arguments.output, "w", encoding="utf-8") as file:
        json.dump(results, file, indent=2, default=str, ensure_ascii=False)

    print(f"\nEverything that came back is in {arguments.output}")

    return results


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="Talk to an AI agent and see what it does. No phone call.")
    parser.add_argument("messages", nargs="*", default=[DEFAULT_MESSAGE], metavar="message",
                        help="what the caller says; several sentences are said in turn, in one conversation")
    parser.add_argument("--experience", default="CustomerSupport", help="the experience whose agent to talk to")
    parser.add_argument("--agent", help="the exact name of any agent of the assistant, instead of --experience")
    parser.add_argument("--forms", default="latest",
                        help="ways of naming the agent, separated by commas: latest, version, unqualified")
    parser.add_argument("--sessions", default="assistance",
                        help="ways of setting the session up, separated by commas: assistance (the default, "
                             "what a contact flow does), self-service, plain")
    parser.add_argument("--contact", help="put a contact behind the session: the ID of a contact, or 'last' for the last call")
    parser.add_argument("--use-case", help="orchestrator use case to send with the message (the Lex bot sends none)")
    parser.add_argument("--language", default="Spanish", help="the language the agent is told the caller speaks")
    parser.add_argument("--caller", default="+10000000000", help="the caller's number the agent is given")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=diagnosis.DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")
    parser.add_argument("--output", default="try_agent.json", help="file for everything that came back")

    return parser.parse_args(argv)


if __name__ == "__main__":
    try_agent(parse_arguments())
