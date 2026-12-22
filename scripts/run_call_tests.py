#!/usr/bin/env python3
"""Call the deployment with simulated customers, and check how the calls went.

    python scripts/run_call_tests.py                  # every call test of the sample
    python scripts/run_call_tests.py charger_error    # one of them, by its file name
    python scripts/run_call_tests.py --list

A call test is a JSON file in ``assets/call_tests``: a brief for a simulated
customer, and what must be true of the call afterwards.

    {
      "name": "A customer's charger shows an error",
      "starts_at": "SignUp",                  the experience whose flow answers the call
      "caller": "+34600000001",               the number it is called from (leave out: no number)
      "before": ["python scripts/..."],       commands that prepare what the call needs
      "customer": {"language": "es-ES", "voice": "Lucia"},
      "goal": "One of your chargers shows an error...",
      "opens_with": "Hola, uno de mis cargadores muestra un error.",
      "knows": {"Name": "Ana García"},        what the customer says when asked
      "expect": {
        "answered_by": ["FrontDoor", "ChargerDoctor"],
        "uses": ["GET_CHARGER_STATUS", "REBOOT_CHARGER", "Complete"],
        "speaks_before": ["REBOOT_CHARGER", "Complete"],
        "says": ["Ana"],
        "ended_by": "agent"
      }
    }

Amazon Connect plays the customer ("Testing and simulation"): it calls the
flow, listens, and answers as the brief says, in the customer's language and
voice. The flow, the agents and their tools run as on a real call. So a tool
that changes something changes it, and a call that is escalated reaches the
queue: stay Offline in the Contact Control Panel while the tests run.

Connect judges a call by an expected outcome, and hangs up as soon as it
finds it met. Its verdict is lenient: asked for a restart and a goodbye, it
was satisfied by the restart and hung up before the goodbye. So the outcome
the script gives it, unless a test has an ``expected_outcome`` of its own, is
only how a call ends: the agent says goodbye and the call is ended. Even so,
Connect now and then hangs up when the customer has what they came for, a
moment before the agent's goodbye. Such a call says nothing about the
agents: when a test expects the agent to end the call and Connect ended it
instead, the test is called again (``--tries``, three by default). Connect
can also refuse to place a call, saying that a limit was reached. That says
nothing about the agents either, and never counts as passed: such a test is
called again in the same way, when the calls it was started with are over.
What the call was about is checked by the script itself, which reads the call
as ``diagnose_call.py`` does and holds ``expect`` against what the agents did:

- ``outcome``        Connect's verdict (checked unless set to false)
- ``answered_by``    the experiences whose agents answered, in order
- ``uses``           tools that were used, in this order (others may come between)
- ``never_uses``     tools that were not used
- ``speaks_before``  tools that were never used without a word: a spoken message in the same
                     reply, or, for a tool that ends the agent's part of the call, the last
                     words the agent gave it, which the flow says
- ``says``           words an agent said or gave a tool as its last words (as it wrote them,
                     not as they were heard)
- ``never_says``     words no agent said. Both take a list, which is about every agent of the
                     call, or the agents by name: {"CustomerSupport": ["Navarro"]} is about what
                     that agent said, whatever the others did
- ``last_words_once`` true: no agent spoke in the reply in which it gave a tool its last
                     words. The flow says those, so the customer would hear both
- ``given``          what an agent was told about the caller: {"ChargerDoctor": {"last_call": "E008"}}
                     holds when the session variable ``last_call`` of that agent had "E008" in it
- ``records``        what Connect gave an agent from its own records about the customer (its
                     business context): {"CustomerSupport": "Ana García", "FrontDoor": false} holds
                     when the first agent was given records with that text in them and the second
                     was given none; true is for any records
- ``contact_attributes``  what the flows kept on the contact, such as what the person who takes an
                     escalated call is shown: {"escalated_by": "ChargerDoctor", "escalation_summary": true}
                     holds when the first attribute has that text in it and the second has a value
- ``ended_by``       "agent" (the flow ended the call) or "caller"
- ``queued``         true: the call was put in a queue for a person; false: it was not

Nobody answers a simulated customer who waits in a queue: Connect lets the
call wait until its five minutes are over. The script stops a run as soon as
its call is in a queue, which is also where a call ends that was escalated
when it should not have been.

For every test the script creates a test case in the instance, runs it, and
deletes it (``--keep`` leaves them, to look at a run in the Connect admin
website under Routing > Tests). ``--at-once`` tests run at the same time.
Everything that was read is written to ``call_tests.json``, which holds the
conversations: git ignores it. The script ends with 1 when a check failed.

It needs the AWS credentials you deploy with and a boto3 that knows the
synthetic customer of a test case (``pip install -U boto3``).
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import diagnose_call as diagnosis
import try_agent as terminal

TESTS_PATH = Path(__file__).parent.parent / "assets" / "call_tests"
OUTPUT = "call_tests.json"

# How the test cases this script creates are called in the instance.
PREFIX = "Call test: "

# A test case with nothing drawn in the designer of the admin website: the
# simulated customer and the checks of this script are the whole test.
CONTENT = json.dumps({"Version": "2019-10-30", "Metadata": {}, "Observations": []})

OVER = ("PASSED", "FAILED", "STOPPED")
WAIT_SECONDS = 420          # Connect ends a run after five minutes
SECONDS_BETWEEN_LOOKS = 5

PHONE_NUMBER = re.compile(r"^\+[1-9]\d{6,14}$")

# What a test file can say, and what a simulated customer is like when the
# file does not say.
KEYS = {"name", "starts_at", "caller", "before", "after", "customer", "goal", "opens_with", "knows",
        "expected_outcome", "max_turns", "attributes", "expect"}
REQUIRED = ("name", "starts_at", "goal")

# What Connect judges a call by when a test does not say: only how it ends.
# Connect hangs up once it finds the outcome met, and an outcome that names
# what the call is about is met before the call is over.
DEFAULT_OUTCOME = (
    "The call is over: the agent has said goodbye and the contact center has ended the call. "
    "This is NOT met while the conversation is still going on. An agent that asks whether the customer needs "
    "anything else has not said goodbye yet, and neither has one whose customer has just said that they need nothing else."
)
CUSTOMER = {"language": "en-US", "voice": "Joanna", "engine": "NEURAL", "style": "CONCISE", "mood": "NEUTRAL",
            "cooperation": "COOPERATIVE", "background": None}
EXPECT = {"outcome", "answered_by", "uses", "never_uses", "speaks_before", "says", "never_says", "last_words_once", "given",
          "records", "contact_attributes", "ended_by", "queued"}
ENDED_BY = {"agent": "CONTACT_FLOW_DISCONNECT", "caller": "CUSTOMER_DISCONNECT"}
# Why a run failed when Connect did not place its call.
NOT_PLACED = "INITIALIZATION_FAILURE"
MAX_TURNS = 12


# -- the test files ------------------------------------------------------------

def problems_of(test):
    """What is wrong with a test file, as a list of sentences."""
    problems = [f"'{key}' is not something a call test has (it has: {', '.join(sorted(KEYS))})" for key in sorted(set(test) - KEYS)]
    problems += [f"'{key}' is missing" for key in REQUIRED if not str(test.get(key) or "").strip()]

    for key, most in (("name", 256), ("goal", 512), ("expected_outcome", 512), ("opens_with", 512)):
        if len(test.get(key) or "") > most:
            problems.append(f"'{key}' is longer than {most} characters")

    if test.get("caller") and not PHONE_NUMBER.match(test["caller"]):
        problems.append(f"'caller' is not a phone number as a phone sends it: {test['caller']}")

    if not 1 <= test.get("max_turns", MAX_TURNS) <= 50:
        problems.append("'max_turns' is between 1 and 50")

    if len(test.get("knows") or {}) > 20:
        problems.append("'knows' has more than 20 things")

    problems += [f"'knows.{name}': a name has at most 32 characters and a value at most 256"
                 for name, value in (test.get("knows") or {}).items() if len(name) > 32 or len(str(value)) > 256]

    problems += [f"'customer.{key}' is not something a customer has (it has: {', '.join(sorted(CUSTOMER))})"
                 for key in sorted(set(test.get("customer") or {}) - set(CUSTOMER))]
    expect = test.get("expect") or {}
    problems += [f"'expect.{key}' is not a check (the checks: {', '.join(sorted(EXPECT))})" for key in sorted(set(expect) - EXPECT)]

    if expect.get("ended_by") not in (None, *ENDED_BY):
        problems.append("'expect.ended_by' is \"agent\" or \"caller\"")

    def a_list_of_words(value):
        return isinstance(value, list) and all(isinstance(one, str) and one.strip() for one in value)

    for key in ("says", "never_says"):
        words = expect.get(key, [])

        if not (a_list_of_words(words) or isinstance(words, dict) and all(a_list_of_words(some) for some in words.values())):
            problems.append(f"'expect.{key}' is a list of words, or names experiences with a list of words each: "
                            "[\"Ana\"] or {\"Orders\": [\"Ana\"]}")

    given = expect.get("given", {})

    if not isinstance(given, dict) or not all(isinstance(variables, dict) for variables in given.values()):
        problems.append("'expect.given' names experiences, and for each the session variables and what they have in them: "
                        "{\"Orders\": {\"last_call\": \"pizza\"}}")

    records = expect.get("records", {})

    if not isinstance(records, dict) or not all(isinstance(words, (bool, str)) for words in records.values()):
        problems.append("'expect.records' names experiences, and for each a text the customer's records it was given have in them, "
                        "true for any records, or false for none: {\"Orders\": \"Ana García\", \"Desk\": false}")

    kept = expect.get("contact_attributes", {})

    if not isinstance(kept, dict) or not all(words is True or isinstance(words, str) for words in kept.values()):
        problems.append("'expect.contact_attributes' names attributes of the contact, and for each what it has in it, or true for any value: "
                        "{\"escalated_by\": \"Orders\", \"escalation_summary\": true}")

    return problems


def load_tests(directory, only=()):
    """The tests of a folder, by file name: all of them, or the ones named."""
    files = {path.stem: path for path in sorted(Path(directory).glob("*.json"))}
    unknown = [name for name in only if name not in files]

    if unknown or not files:
        sys.exit(f"No call test called {', '.join(unknown) or 'anything'} in {directory}. There: {', '.join(files) or 'none'}.")

    tests, wrong = [], []

    for name in only or files:
        test = {"id": name, **json.loads(files[name].read_text(encoding="utf-8"))}
        wrong += [f"{files[name].name}: {problem}" for problem in problems_of({key: value for key, value in test.items() if key != "id"})]
        tests.append(test)

    if wrong:
        sys.exit("The call tests cannot be run:\n  " + "\n  ".join(wrong))

    return tests


def test_case_of(test, flow_id):
    """A test file as Connect takes a test case."""
    customer = {**CUSTOMER, **(test.get("customer") or {})}
    voice = {"FlowId": flow_id, "TranscriptionLanguageCodes": [customer["language"]]}

    if test.get("caller"):
        voice["SourcePhoneNumber"] = test["caller"]

    persona = {
        "Name": test["name"][:64], "Language": customer["language"], "Voice": customer["voice"], "VoiceEngine": customer["engine"],
        "CommunicationStyle": customer["style"], "EmotionalState": customer["mood"], "Cooperativeness": customer["cooperation"],
    }

    if customer["background"]:
        persona["DomainKnowledge"] = customer["background"]

    scenario = {
        "Name": test["name"], "Goal": test["goal"], "ExpectedOutcome": test.get("expected_outcome") or DEFAULT_OUTCOME,
        "StopConditions": {"MaxTurns": test.get("max_turns", MAX_TURNS)},
    }

    if test.get("opens_with"):
        scenario["InitialQuery"] = test["opens_with"]

    if test.get("knows"):
        scenario["KnownInputs"] = [{"InputName": name, "InputValue": str(value)} for name, value in test["knows"].items()]

    return {
        "Name": (PREFIX + test["id"])[:127],
        "Description": test["name"][:500],
        "Content": CONTENT,
        "Status": "PUBLISHED",
        "EntryPoint": {"Type": "VOICE_CALL", "VoiceCallEntryPointParameters": voice},
        "InitializationData": json.dumps({"Attributes": test.get("attributes") or {}}),
        "SyntheticCustomerConfiguration": {"Enabled": True, "Persona": persona, "Scenario": scenario},
    }


# -- running --------------------------------------------------------------------

def knows_the_synthetic_customer(connect):
    """Whether this boto3 can send the synthetic customer of a test case."""
    return "SyntheticCustomerConfiguration" in connect.meta.service_model.operation_model("CreateTestCase").input_shape.members


def why(error):
    """What a refused call says, with the problems of a test case that is not valid."""
    problems = [problem.get("message") for problem in (getattr(error, "response", None) or {}).get("Problems", [])]

    return f"{error}{' (' + '; '.join(filter(None, problems)) + ')' if problems else ''}"


def commands_that_failed(commands, values, printed):
    """Run the commands of a test, in order, until one fails. What each one
    printed is added to ``printed``. Returns what failed, or None."""
    for command in commands or []:
        words = shlex.split(command.format(**values))

        if words and words[0] in ("python", "python3"):
            words[0] = sys.executable       # the Python this script runs with

        print(f"      $ {command.format(**values)}")
        done = subprocess.run(words, capture_output=True, text=True, cwd=Path(__file__).parent.parent)
        output = f"{done.stdout}\n{done.stderr}".strip()
        printed.append({"command": command.format(**values), "ended_with": done.returncode, "printed": output})

        if done.returncode:
            return f"'{command}' ended with {done.returncode}: {diagnosis.short(output, 600)}"

    return None


def records_of(connect, instance_id, test_case_id, execution_id):
    records, token = [], None

    while True:
        page = connect.list_test_case_execution_records(
            InstanceId=instance_id, TestCaseId=test_case_id, TestCaseExecutionId=execution_id,
            MaxResults=100, **({"NextToken": token} if token else {}),
        )
        records += page.get("ExecutionRecords", [])
        token = page.get("NextToken")

        if not token:
            break

    for record in records:
        try:
            record["Record"] = json.loads(record.get("Record"))
        except (TypeError, ValueError):
            pass

    return records


def contact_of(records):
    """The contact of a run: the call Connect placed."""
    return next(
        (record["Record"].get("ContactId") for record in records
         if isinstance(record.get("Record"), dict) and record["Record"].get("ContactId")), None,
    )


def in_a_queue(contact):
    """Whether a call was put in a queue for a person."""
    return bool(((contact or {}).get("QueueInfo") or {}).get("Id"))


def waits_for_a_person(connect, instance_id, run):
    """Whether the call of a run that is still going on is in a queue. A run
    that cannot be looked at is taken not to be."""
    try:
        if not run.get("contact_id"):
            run["contact_id"] = contact_of(records_of(connect, instance_id, run["test_case_id"], run["execution_id"]))

        if not run.get("contact_id"):
            return False

        return in_a_queue(connect.describe_contact(InstanceId=instance_id, ContactId=run["contact_id"])["Contact"])
    except (ClientError, BotoCoreError):
        return False


def wait_for(connect, instance_id, running, wait=WAIT_SECONDS):
    """Look at the runs until all have ended. A run whose call is put in a
    queue is stopped there: nobody answers a simulated customer, and Connect
    would let the call wait until the run's five minutes are over. A run that
    does not end in time is stopped too."""
    waited = 0

    while any(run["status"] not in OVER for run in running) and waited < wait:
        time.sleep(SECONDS_BETWEEN_LOOKS)
        waited += SECONDS_BETWEEN_LOOKS

        for run in running:
            if run["status"] in OVER:
                continue

            run["status"] = connect.get_test_case_execution_summary(
                InstanceId=instance_id, TestCaseId=run["test_case_id"], TestCaseExecutionId=run["execution_id"],
            ).get("Status")

            if run["status"] not in OVER and waits_for_a_person(connect, instance_id, run):
                try:
                    connect.stop_test_case_execution(
                        InstanceId=instance_id, TestCaseId=run["test_case_id"], TestCaseExecutionId=run["execution_id"],
                    )
                    run.update(status="STOPPED", stopped_in_the_queue=True)
                except (ClientError, BotoCoreError):
                    pass        # it goes on waiting, as it would have

    for run in running:
        if run["status"] not in OVER:
            run["stopped"] = True

            try:
                connect.stop_test_case_execution(
                    InstanceId=instance_id, TestCaseId=run["test_case_id"], TestCaseExecutionId=run["execution_id"],
                )
            except (ClientError, BotoCoreError) as error:
                run["stopped"] = str(error)


# -- reading the call ------------------------------------------------------------

def name_of(tool):
    """What a tool is called by the people who wrote it: the name it has in
    its gateway for a tool that comes from one, its name in the agent
    otherwise."""
    tool_id = tool.get("toolId") or ""

    return tool_id.rsplit("__", 1)[-1] if tool_id.startswith("gateway_") and "__" in tool_id else tool["toolName"]


def tool_names(qconnect, assistant_id):
    """{the name a tool has in a trace: the name its authors gave it}, for the
    tools of every agent of the deployment."""
    names = {}

    for summary in diagnosis.pages(qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin="CUSTOMER"):
        if summary.get("type") != "ORCHESTRATION":
            continue

        agent = qconnect.get_ai_agent(assistantId=assistant_id, aiAgentId=summary["aiAgentId"])["aiAgent"]
        configuration = agent.get("configuration", {}).get("orchestrationAIAgentConfiguration", {})
        names.update({tool["toolName"]: name_of(tool) for tool in configuration.get("toolConfigurations", [])})

    return names


def experience_of(agent_name):
    named = terminal.AGENT_NAME.match(agent_name or "")

    return named["experience"] if named else agent_name


# The session variables of a prompt written by voice_agent_prompt, as a trace
# keeps them: the prompt the model ran with, every variable filled in.
_GIVEN = re.compile(r"<custom_variables>\n(.*?)\n</custom_variables>", re.DOTALL)
_VARIABLE = re.compile(
    r"^- ([A-Za-z_][A-Za-z0-9_]*): (.*?)(?=\n- [A-Za-z_][A-Za-z0-9_]*: |\nA variable that reads |\Z)", re.MULTILINE | re.DOTALL,
)


# Business context in the prompt of a reply, as a trace keeps it: what
# Connect read from its own records for the agent, each source in a wrapper
# of its own.
_RECORDS = re.compile(r"<session_context\b[^>]*>.*?</session_context>", re.DOTALL)


def customer_records(span):
    """What Connect gave an agent from its own records for one of its
    replies: the customer profile of the contact, for one. None when the
    prompt of the reply had none."""
    prompt = "\n".join((part.get("text") or {}).get("value", "") for part in span.get("attributes", {}).get("systemInstructions") or [])
    records = _RECORDS.search(prompt)

    return records[0] if records else None


def given_to(span):
    """What the flow told an agent about the call: its session variables, as
    the prompt of one of its replies had them."""
    prompt = "\n".join((part.get("text") or {}).get("value", "") for part in span.get("attributes", {}).get("systemInstructions") or [])
    variables = _GIVEN.search(prompt)

    return {name: value.strip() for name, value in _VARIABLE.findall(variables[1])} if variables else {}


# The input of a tool that ends an agent's part of a call in which the agent
# writes its last words to the customer. The flow says them
# (connect_pattern/contact_flows.py).
LAST_WORDS = "last_words"


def inputs_of(tool_use):
    """What an agent gave a tool. A trace keeps it as JSON text."""
    arguments = tool_use.get("arguments")

    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return {}

    return arguments if isinstance(arguments, dict) else {}


def what_happened(spans, names):
    """What the agents did on a call, from its trace: who answered, what each
    was given by its flow, what was said, and which tools were used, each
    with whether the agent spoke in the reply it used the tool in and the
    last words it gave the tool. Last words are said to the customer, by the
    flow: they are among what was said."""
    said, tools, given, records = [], [], {}, {}

    for span in spans:
        if span.get("spanName") != "inference":
            continue

        attributes = span.get("attributes", {})
        agent = experience_of(attributes.get("aiAgentName"))
        spoke = False
        # As the agent's first reply had them: what it started from.
        given.setdefault(agent, given_to(span))
        # The records of the first reply that had any: they may be read before each turn.
        records[agent] = records.get(agent) or customer_records(span)

        for message in attributes.get("outputMessages") or []:
            for value in message.get("values", []):
                text = (value.get("text") or {}).get("value", "").strip() if "text" in value else ""

                if text:
                    spoke = True
                    said.append({"agent": agent, "text": text})
                elif "toolUse" in value:
                    name = value["toolUse"].get("name", "?")
                    last_words = str(inputs_of(value["toolUse"]).get(LAST_WORDS) or "").strip()
                    tools.append({"agent": agent, "tool": names.get(name, name), "spoke": spoke, "last_words": last_words})

                    if last_words:
                        said.append({"agent": agent, "text": last_words, "said_by": "the flow"})

    return {
        "answered_by": [experience_of(name) for name in terminal.who_answered(spans)],
        "given": given, "records": records, "said": said, "tools": tools,
    }


def read_call(connect, qconnect, instance_id, records, names_by_assistant):
    """The contact of a run, what its agents did, and what the flows kept on
    the contact (its attributes)."""
    contact_id = contact_of(records)
    nothing = {"answered_by": [], "given": {}, "records": {}, "said": [], "tools": [], "attributes": {}}

    if not contact_id:
        return None, nothing

    contact = connect.describe_contact(InstanceId=instance_id, ContactId=contact_id)["Contact"]
    attributes = connect.get_contact_attributes(InstanceId=instance_id, InitialContactId=contact_id).get("Attributes") or {}
    session_arn = (contact.get("WisdomInfo") or {}).get("SessionArn")

    if not session_arn:
        return contact, {**nothing, "attributes": attributes}

    assistant_id, session_id = session_arn.split("/")[-2:]

    if assistant_id not in names_by_assistant:
        names_by_assistant[assistant_id] = tool_names(qconnect, assistant_id)

    spans = terminal.read_trace(qconnect, assistant_id, session_id, turns=0)

    return contact, {**what_happened(spans, names_by_assistant[assistant_id]), "attributes": attributes}


# -- checking ---------------------------------------------------------------------

def _same(one, other):
    return re.sub(r"[^a-z0-9]", "", str(one).lower()) == re.sub(r"[^a-z0-9]", "", str(other).lower())


def _in_order(wanted, used):
    """Whether the tools wanted were used in this order; others may come between."""
    left = iter(used)

    return all(any(_same(want, tool) for tool in left) for want in wanted)


def outcome_of(records):
    """Connect's own verdict: (met, what it says happened)."""
    for record in records:
        body = record.get("Record")

        if isinstance(body, dict) and body.get("Identifier") == "SyntheticExpectedOutcome":
            actual = ((body.get("Event") or {}).get("Properties") or {}).get("ActualOutcome")

            return body.get("Status") == "PASSED", actual

    return False, None


def _words(wanted):
    """What ``says`` or ``never_says`` asks for, as (agent, words): a list is
    about every agent of the call (agent None), {agent: [words]} about one."""
    if isinstance(wanted, dict):
        return [(agent, words) for agent, several in wanted.items() for words in several]

    return [(None, words) for words in wanted or []]


def checks_of(test, status, records, contact, happened):
    """Every check of a test as (what was checked, whether it holds, what was seen)."""
    expect = test.get("expect") or {}
    used = [tool["tool"] for tool in happened["tools"]]
    checks = []

    def said_by(agent=None):
        """What an agent said, or what all of them did, in small letters."""
        return " \n ".join(line["text"] for line in happened["said"] if agent is None or _same(line.get("agent"), agent)).lower()

    def answered(agent):
        return any(_same(agent, name) for name in happened["answered_by"])

    if expect.get("outcome", True):
        met, actual = outcome_of(records)
        # The verdict, not how the run ended: a call that is met and then
        # waits in a queue ends as a run that took too long.
        checks.append(("Connect says the expected outcome was met", met, actual or f"Connect gave no verdict (the run ended {status})"))

    if "answered_by" in expect:
        checks.append((
            f"answered by {', '.join(expect['answered_by']) or 'no agent'}",
            len(expect["answered_by"]) == len(happened["answered_by"])
            and all(_same(*pair) for pair in zip(expect["answered_by"], happened["answered_by"])),
            f"answered by {', '.join(happened['answered_by']) or 'no agent'}",
        ))

    if "uses" in expect:
        checks.append((f"uses {', '.join(expect['uses'])}, in this order", _in_order(expect["uses"], used), f"used {', '.join(used) or 'no tool'}"))

    for tool in expect.get("never_uses", []):
        checks.append((f"never uses {tool}", not any(_same(tool, one) for one in used), f"used {', '.join(used) or 'no tool'}"))

    for tool in expect.get("speaks_before", []):
        silent = [use for use in happened["tools"] if _same(tool, use["tool"]) and not use["spoke"] and not use.get("last_words")]
        times = sum(_same(tool, use["tool"]) for use in happened["tools"])
        checks.append((
            f"speaks before {tool}", bool(times) and not silent,
            f"{tool} was used {times} times, {len(silent)} of them without a word" if times else f"{tool} was not used",
        ))

    if expect.get("last_words_once"):
        # The flow says the last words an agent gives a tool. An agent that
        # also spoke in that reply has the customer hear both: often the same
        # thing twice, in other words.
        twice = [f"{use['agent']} spoke in the reply in which it gave {use['tool']} its last words"
                 for use in happened["tools"] if use.get("last_words") and use["spoke"]]
        checks.append((
            "last words are said once", not twice,
            "; ".join(twice) + ": the customer heard both" if twice else "no agent spoke in a reply in which it gave a tool its last words",
        ))

    for key, wanted in (("says", True), ("never_says", False)):
        for agent, words in _words(expect.get(key)):
            heard = words.lower() in said_by(agent)
            checks.append((
                f"{f'{agent} ' if agent else ''}{'says' if wanted else 'never says'} \"{words}\"", heard is wanted,
                f"{agent or 'an agent'} said it" if heard else f"{agent} did not answer" if agent and not answered(agent)
                else f"{agent} did not say it" if agent else "no agent said it",
            ))

    for agent, variables in (expect.get("given") or {}).items():
        theirs = next((values for name, values in (happened.get("given") or {}).items() if _same(name, agent)), None)

        for variable, words in variables.items():
            value = (theirs or {}).get(variable)
            checks.append((
                f"{agent} is given {variable} with \"{words}\"",
                value is not None and str(words).lower() in value.lower(),
                f"{variable} = {value}" if value is not None
                else f"{agent} was given no {variable}" if theirs is not None else f"{agent} did not answer",
            ))

    for agent, words in (expect.get("records") or {}).items():
        answered = [name for name in (happened.get("records") or {}) if _same(name, agent)]
        theirs = (happened.get("records") or {}).get(answered[0]) if answered else None
        seen = (f"{agent} did not answer" if not answered else f"{agent} was given no records" if theirs is None
                else f"{agent} was given: {theirs}")

        if words is False:
            checks.append((f"{agent} is given no records of the customer", bool(answered) and theirs is None, seen))
        else:
            checks.append((
                f"{agent} is given the customer's records" + ("" if words is True else f" with \"{words}\""),
                theirs is not None and (words is True or words.lower() in theirs.lower()), seen,
            ))

    for name, words in (expect.get("contact_attributes") or {}).items():
        value = (happened.get("attributes") or {}).get(name)
        seen = f"the contact has no {name}" if value is None else f"{name} is empty" if not value.strip() else f"{name} = {value}"

        if words is True:
            checks.append((f"the contact has {name}", bool(value and value.strip()), seen))
        else:
            checks.append((f"the contact has {name} with \"{words}\"", value is not None and str(words).lower() in value.lower(), seen))

    if "ended_by" in expect:
        reason = (contact or {}).get("DisconnectReason")
        checks.append((f"the call is ended by the {expect['ended_by']}", reason == ENDED_BY[expect["ended_by"]], f"it ended with {reason}"))

    if "queued" in expect:
        checks.append((
            "the call is put in a queue for a person" if expect["queued"] else "the call is not put in a queue",
            in_a_queue(contact) is bool(expect["queued"]), "it was put in a queue" if in_a_queue(contact) else "it was not put in a queue",
        ))

    return [{"check": check, "passed": bool(passed), "seen": seen} for check, passed, seen in checks]


def hung_up_on(test, result):
    """Whether Connect ended a call that the agent was expected to end: it
    found its outcome met and hung up, a moment before the agent's last
    words. Such a call was cut short by the test, not by the agents."""
    met, _ = outcome_of(result.get("records", []))

    return (
        (test.get("expect") or {}).get("ended_by") == "agent" and met
        and (result.get("contact") or {}).get("DisconnectReason") == ENDED_BY["caller"]
    )


def not_placed(records):
    """Why Connect did not place the call of a run, or None when it did. It
    can refuse a call ("limit reached"): the run then fails without a
    contact, which says nothing about the agents."""
    for record in records:
        body = record.get("Record")
        reason = body.get("CompletionReason") if isinstance(body, dict) else None

        if isinstance(reason, dict) and NOT_PLACED in (reason.get("FailureReasons") or []):
            return reason.get("Message") or NOT_PLACED

    return None


def print_result(test, result):
    passed = result.get("passed")
    print(f"\n== {test['id']}: {test['name']}")
    print(f"   {'PASSED' if passed else 'FAILED'}" + (f"  (contact {result['contact_id']})" if result.get("contact_id") else "")
          + (f"  at call {result['calls']}" if result.get("calls", 1) > 1 else ""))

    if result.get("error"):
        print(f"   !! {result['error']}")

    if result.get("note"):
        print(f"   {result['note']}")

    for record in result.get("records", []):
        body = record.get("Record")

        if record.get("RecordType") == "MESSAGE" and isinstance(body, dict):
            print(f"   {'customer' if body.get('Actor') == 'Customer' else 'heard   '}: {diagnosis.short(body.get('Text'), 300)}")

    for check in result.get("checks", []):
        print(f"   {'ok  ' if check['passed'] else 'FAIL'} {check['check']}: {diagnosis.short(check['seen'], 300)}")


# -- the whole run -----------------------------------------------------------------

def run_tests(arguments, session=None):
    tests = load_tests(arguments.tests, arguments.names)

    if arguments.list:
        for test in tests:
            print(f"{test['id']:28} {test['name']}  (starts at {test['starts_at']}, from {test.get('caller') or 'no number'})")

        return {}

    session = session or boto3.Session(region_name=arguments.region)
    connect, qconnect = session.client("connect"), session.client("qconnect")

    if not knows_the_synthetic_customer(connect):
        sys.exit(f"boto3 {boto3.__version__} does not know the synthetic customer of a test case yet. "
                 "Upgrade it (pip install -U boto3) and run the script again.")

    report = diagnosis.Report()
    instance = diagnosis.find_instance(report, connect, arguments.instance)
    instance_id = instance["Id"]
    flows = {
        flow["Name"]: flow["Id"] for flow in diagnosis.pages(
            connect, "list_contact_flows", "ContactFlowSummaryList", InstanceId=instance_id, ContactFlowTypes=["CONTACT_FLOW"],
        )
    }
    # The test cases of the instance by name: one that an earlier run left
    # behind under the name of a test is replaced.
    existing = {
        summary["Name"]: summary["Id"]
        for summary in diagnosis.pages(connect, "list_test_cases", "TestCaseSummaryList", InstanceId=instance_id)
    }
    results, names_by_assistant = {}, {}

    def save():
        with open(arguments.output, "w", encoding="utf-8") as file:
            json.dump(results, file, indent=2, default=str, ensure_ascii=False)

    waiting, calls = list(tests), {}

    while waiting:
        batch, waiting, running = waiting[:arguments.at_once], waiting[arguments.at_once:], []
        report.section(f"Calling: {', '.join(test['id'] for test in batch)}")

        for test in batch:
            calls[test["id"]] = calls.get(test["id"], 0) + 1
            result = results[test["id"]] = {"name": test["name"], "passed": False, "calls": calls[test["id"]], "commands": []}
            values = {"caller": test.get("caller", ""), "region": arguments.region, "instance": arguments.instance}

            if test["starts_at"] not in flows:
                result["error"] = f"No contact flow called '{test['starts_at']}'. Flows here: {', '.join(sorted(flows))}."
                continue

            result["error"] = commands_that_failed(test.get("before"), values, result["commands"])

            if result["error"]:
                continue

            del result["error"]
            wanted = test_case_of(test, flows[test["starts_at"]])

            try:
                if wanted["Name"] in existing:
                    connect.delete_test_case(InstanceId=instance_id, TestCaseId=existing.pop(wanted["Name"]))

                test_case_id = existing[wanted["Name"]] = connect.create_test_case(InstanceId=instance_id, **wanted)["TestCaseId"]
                run = {"test": test, "test_case_id": test_case_id, "values": values}
                running.append(run)
                started = connect.start_test_case_execution(InstanceId=instance_id, TestCaseId=test_case_id)
                run.update(execution_id=started["TestCaseExecutionId"], status=started.get("Status"))
                report.line(f"{test['id']}: calling")
            except (ClientError, BotoCoreError) as error:
                result["error"] = f"The call could not be started: {why(error)}"

        started = [run for run in running if "execution_id" in run]

        try:
            wait_for(connect, instance_id, started)
        finally:
            for run in running:
                test, result = run["test"], results[run["test"]["id"]]

                try:
                    if "execution_id" in run:
                        result["status"] = run["status"]
                        result["records"] = records_of(connect, instance_id, run["test_case_id"], run["execution_id"])
                        contact, happened = read_call(connect, qconnect, instance_id, result["records"], names_by_assistant)
                        result.update(contact_id=(contact or {}).get("Id"), contact=contact, happened=happened)
                        result["checks"] = checks_of(test, run["status"], result["records"], contact, happened)
                        result["passed"] = all(check["passed"] for check in result["checks"])

                        if run.get("stopped"):
                            result["error"] = f"The call did not end in {WAIT_SECONDS} seconds and was stopped."
                            result["passed"] = False
                        elif run.get("stopped_in_the_queue"):
                            result["note"] = "The call was put in a queue for a person, and the run was stopped there."
                except (ClientError, BotoCoreError) as error:
                    result["error"] = f"The call could not be read: {error}"
                finally:
                    if not arguments.keep:
                        report.attempt(f"delete the test case of {test['id']}", connect.delete_test_case,
                                       InstanceId=instance_id, TestCaseId=run["test_case_id"])
                        existing = {name: case_id for name, case_id in existing.items() if case_id != run["test_case_id"]}

                    failed = commands_that_failed(test.get("after"), run["values"], result["commands"])

                    if failed:
                        result["error"] = failed
                        result["passed"] = False

                refused = not_placed(result.get("records", []))

                if refused:
                    # There was no call: no check says anything, and a test without checks has not passed either.
                    result.update(passed=False, checks=[])

                    if result["calls"] < arguments.tries:
                        report.line(f"{test['id']}: Connect did not place the call ({refused}). It is called again.")
                        waiting.append(test)
                    else:
                        result["error"] = f"Connect did not place the call, {result['calls']} times out of {result['calls']}: {refused}"
                elif hung_up_on(test, result):
                    if result["calls"] < arguments.tries:
                        report.line(f"{test['id']}: Connect hung up before the call was over. It is called again.")
                        waiting.append(test)
                    else:
                        result["note"] = (f"Connect hung up before the call was over, {result['calls']} times out of "
                                          f"{result['calls']}: how the call ends was not seen.")

            save()

    for test in tests:
        print_result(test, results[test["id"]])

    passed = sum(result["passed"] for result in results.values())
    print(f"\n{passed} of {len(tests)} call tests passed. Everything that was read is in {arguments.output}")

    return results


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="Call the deployment with simulated customers and check how the calls went.")
    parser.add_argument("names", nargs="*", metavar="test", help="the tests to run, by file name without .json (default: all)")
    parser.add_argument("--list", action="store_true", help="only list the tests")
    parser.add_argument("--tests", default=str(TESTS_PATH), help="the folder of the test files (default: assets/call_tests)")
    parser.add_argument("--at-once", type=int, default=3, choices=range(1, 6), metavar="1-5",
                        help="how many calls are placed at the same time (default: %(default)s)")
    parser.add_argument("--tries", type=int, default=3, choices=range(1, 6), metavar="1-5",
                        help="how many times a test is called when Connect hangs up before the call is over, or does not place it "
                             "(default: %(default)s)")
    parser.add_argument("--keep", action="store_true", help="leave the test cases in the instance")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=diagnosis.DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")
    parser.add_argument("--output", default=OUTPUT, help="file for everything that was read")

    return parser.parse_args(argv)


def main(argv=None):
    results = run_tests(parse_arguments(argv))

    return 0 if all(result["passed"] for result in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
