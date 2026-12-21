"""Contact flows built from a JSON template with placeholders.

A template is a flow exported from the flow designer in which the ARNs and IDs
of one deployment were replaced by placeholders. Two forms are used:

- ``${NAME}`` inside a JSON string, replaced by a text value;
- ``"${NAME}"`` as a whole JSON value (quotes included), replaced by an object.

The placeholders an ``Experience`` fills in are listed in ``experience.py``.

The pattern ships three templates:

- the agentic voice flow: it finds the caller's country, loads their language
  row, sets the voice, greets, and lets the AI agent hold the conversation
  until the agent ends it or escalates to the queue;
- the queue hold flow: what a caller hears while waiting for a person;
- the escalation summary flow: what the agent workspace shows that person
  about the call, when the pattern has an escalation summary.
"""

import hashlib
import json
import re
import uuid
from typing import Any, Dict, List, Mapping, Sequence, Tuple, Union

from aws_cdk import Aws, Stack, aws_connect as connect
from constructs import Construct

from ._common import ASSETS_PATH
from .instance import ConnectInstance, depend_on_instance
from .props import ConnectPatternProps
from .voice import LANG_CONFIG_QUERY

AGENTIC_VOICE_FLOW_PATH = ASSETS_PATH / "flows" / "agentic_voice.json"
QUEUE_HOLD_FLOW_PATH = ASSETS_PATH / "flows" / "queue_hold.json"
ESCALATION_SUMMARY_FLOW_PATH = ASSETS_PATH / "flows" / "escalation_summary.json"

# Where a flow finds the tool with which the agent gave the contact back, and
# what the agent gave that tool: each input under its name.
TOOL_ATTRIBUTE = "$.Lex.SessionAttributes.Tool"
TOOL_INPUT_NAMESPACE = "$.Lex.SessionAttributes."

# The input of a tool that gives the contact back in which the agent writes
# what the customer hears last, and where a flow finds it. The flow says it:
# an agent that has given the call back has no turn left to speak in.
LAST_WORDS = "last_words"
LAST_WORDS_ATTRIBUTE = TOOL_INPUT_NAMESPACE + LAST_WORDS

# Where a flow finds the attributes of its contact. The flow that shows the
# escalation summary runs for a contact of its own, which Connect gives a
# copy of the attributes of the call.
ATTRIBUTE_NAMESPACE = "$.Attributes."

# The view AWS ships for a screen that shows information ("Detail"), as a
# flow names it: with its version.
DETAIL_VIEW = "view/detail:1"

# Contact attribute a flow sets to "true" before it transfers its caller to
# the flow of another experience. That flow then greets the caller with the
# transfer prompt of its language row instead of the welcome prompt.
TRANSFERRED_ATTRIBUTE = "transferred"

# What a prompt reads as {{$.Custom.<key>}} unless a flow sets its own session
# data: the caller's language and number, and how the caller reached the
# agent. The flow says one line to the caller before the agent's first turn,
# the welcome prompt or, to a caller another experience transferred, the
# transfer prompt. The agent does not hear it, and a transferred caller comes
# with a conversation the agent was not part of: an agent that was not told
# took a "yes" to a question it had not seen for a wish to speak to a person,
# and spoke of what a colleague had done as its own (seen on calls).
DEFAULT_SESSION_DATA = {
    "language_name": f"$.DataTables.{LANG_CONFIG_QUERY}.language_name",
    "customer_address": "$.CustomerEndpoint.Address",
    "transferred": ATTRIBUTE_NAMESPACE + TRANSFERRED_ATTRIBUTE,
    "welcome_prompt": f"$.DataTables.{LANG_CONFIG_QUERY}.welcome_prompt",
    "transfer_prompt": f"$.DataTables.{LANG_CONFIG_QUERY}.transfer_prompt",
}

# Where a flow finds what its look-up of the caller in Customer Profiles
# found: "$.Customer.FirstName", "$.Customer.Attributes.Plan"...
PROFILE_NAMESPACE = "$.Customer."

# With the session data, a flow tells the function that sets it the names of
# all its variables. The function then sets every one of them, also when the
# flow passed nothing for one: a prompt must not be left with the name of a
# variable where a value should be.
SESSION_VARIABLES_PARAMETER = "_variables"

_PLACEHOLDER = re.compile(r"\$\{[A-Z0-9_]+\}")


def profile_fields(session_data: Mapping[str, str]) -> List[str]:
    """The fields of the caller's customer profile a flow has to keep for its
    session data to read them: the look-up only keeps the fields it is asked
    for. The account number when the session data reads none, which is what
    the flow kept before it could be told."""
    fields = sorted({
        value[len(PROFILE_NAMESPACE):] for value in session_data.values() if value.startswith(PROFILE_NAMESPACE)
    })

    return fields or ["AccountNumber"]


def render_flow_template(template: str, values: Mapping[str, Union[str, Mapping[str, Any], Sequence[Any]]]) -> str:
    """Replace the placeholders of ``template``. ``values`` maps a placeholder
    name (without ``${}``) to a string, or to a mapping or a list for object
    placeholders."""
    content = template

    for name, value in values.items():
        placeholder = "${" + name + "}"

        if isinstance(value, str):
            content = content.replace(placeholder, value)
        else:
            content = content.replace(f'"{placeholder}"', json.dumps(value))

    unresolved = sorted(set(_PLACEHOLDER.findall(content)))

    if unresolved:
        raise ValueError(
            f"The contact flow template uses placeholders that have no value: {', '.join(unresolved)}."
        )

    return content


def say_last_words(content: str) -> str:
    """Make a rendered flow say the last words of its agent.

    An agent ends its part of a call with a tool: the one that ends the
    call, the one that passes the caller to a person, or one that transfers
    them to another experience. Each takes the agent's last words to the
    customer. Before the flow looks at which tool it was, it says them, in
    the voice the agent spoke with. Then it goes on as it did, and it goes
    on the same when there is nothing to say or it cannot be said.

    The agent could say them itself, in the reply in which it uses the tool,
    and was told to. It did not always: a call ended without a goodbye, and a
    caller was put in a queue without a word (seen on calls). What the flow
    says, it says every time.
    """
    flow = json.loads(content)
    checks = [
        action for action in flow["Actions"]
        if action["Type"] == "Compare" and action["Parameters"].get("ComparisonValue") == TOOL_ATTRIBUTE
    ]

    if len(checks) != 1:
        raise ValueError(
            f"A flow needs one block that branches on {TOOL_ATTRIBUTE}, where it says the agent's last words; "
            f"the contact flow template has {len(checks)}."
        )

    check, name = checks[0]["Identifier"], "Say the last words"

    # Whatever led to the branch leads to the last words now.
    for action in flow["Actions"]:
        transitions = action.get("Transitions") or {}

        if transitions.get("NextAction") == check:
            transitions["NextAction"] = name

        for kind in ("Conditions", "Errors"):
            for branch in transitions.get(kind) or []:
                if branch["NextAction"] == check:
                    branch["NextAction"] = name

    flow["Actions"].append({
        "Parameters": {"SkipWhenDTMFBufferEnabled": "false", "Text": LAST_WORDS_ATTRIBUTE},
        "Identifier": name,
        "Type": "MessageParticipant",
        "Transitions": {"NextAction": check, "Errors": [{"NextAction": check, "ErrorType": "NoMatchingError"}]},
    })
    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    place = metadata.get(check, {}).get("position", {"x": 0, "y": 0})
    metadata[name] = {
        "position": {"x": place["x"] - 290, "y": place["y"] + 260},
        "isFriendlyName": True,
        "parameters": {"Text": {"useDynamic": True}},
        "useDynamic": True,
    }

    return json.dumps(flow, indent=2, ensure_ascii=False)


def add_transfers(content: str, transfers: Sequence[Tuple[str, str, str]]) -> str:
    """Make a rendered flow send its caller to other flows.

    ``transfers`` is, for each flow, ``(tool, name, ARN of the flow)``. When
    the agent gives the contact back with that tool, the flow marks the
    contact as transferred and hands it to the other flow, which runs from
    its start: it loads its own language row, sets its own voice, says its
    transfer prompt and lets its own agent talk.

    The flow must have the block that branches on the tool the agent used,
    as the agentic voice flow has: the branches are added to it. A transfer
    that fails ends where a tool the flow does not know ends.
    """
    flow = json.loads(content)
    checks = [
        action for action in flow["Actions"]
        if action["Type"] == "Compare" and action["Parameters"].get("ComparisonValue") == TOOL_ATTRIBUTE
    ]

    if len(checks) != 1:
        raise ValueError(
            f"A flow that transfers callers needs one block that branches on {TOOL_ATTRIBUTE}; "
            f"the contact flow template has {len(checks)}."
        )

    (check,) = checks
    failure = check["Transitions"]["NextAction"]
    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    check_metadata = metadata.setdefault(check["Identifier"], {})
    place = check_metadata.get("position", {"x": 0, "y": 0})

    for number, (tool, name, flow_arn) in enumerate(transfers):
        mark, transfer = f"Mark transfer to {name}", f"Transfer to {name}"

        check["Transitions"]["Conditions"].append({
            "NextAction": mark,
            "Condition": {"Operator": "Equals", "Operands": [tool]},
        })
        check_metadata.setdefault("conditionMetadata", []).append({
            # The same on every synth.
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"transfer:{tool}")),
            "operator": {"name": "Equals", "value": "Equals", "shortDisplay": "="},
            "value": tool,
        })

        flow["Actions"].append({
            "Parameters": {"Attributes": {TRANSFERRED_ATTRIBUTE: "true"}, "TargetContact": "Current"},
            "Identifier": mark,
            "Type": "UpdateContactAttributes",
            # The caller is transferred also when the mark cannot be set:
            # the other flow then says its welcome prompt.
            "Transitions": {"NextAction": transfer, "Errors": [{"NextAction": transfer, "ErrorType": "NoMatchingError"}]},
        })
        flow["Actions"].append({
            "Parameters": {"ContactFlowId": flow_arn},
            "Identifier": transfer,
            "Type": "TransferToFlow",
            "Transitions": {"NextAction": failure, "Errors": [{"NextAction": failure, "ErrorType": "NoMatchingError"}]},
        })

        row = place["y"] + 560 + 220 * number
        metadata[mark] = {"position": {"x": place["x"], "y": row}, "isFriendlyName": True}
        metadata[transfer] = {
            "position": {"x": place["x"] + 290, "y": row},
            "isFriendlyName": True,
            "parameters": {"ContactFlowId": {"displayName": name}},
            "contactFlow": {"text": name, "id": flow_arn},
        }

    return json.dumps(flow, indent=2, ensure_ascii=False)


# What Connect is known to take in the name of a block. It refuses a
# parenthesis ("Invalid characters in identifier"), and CloudFormation does
# not pass that message on.
_BLOCK_NAME = re.compile(r"[A-Za-z0-9 -]+")


def block_names(content: str) -> List[str]:
    return [action["Identifier"] for action in json.loads(content).get("Actions", [])]


def check_block_names(content: str, of_the_template: Sequence[str] = ()) -> str:
    """Refuse a flow with a block that Connect would refuse for its name.

    The blocks the pattern adds to a flow are named after experiences and
    tools. A name with other characters in it is found here, when the app is
    synthesized, and not by a deployment that fails. The blocks
    ``of_the_template`` are left alone: their names are the template's."""
    wrong = [name for name in block_names(content) if name not in of_the_template and not _BLOCK_NAME.fullmatch(name)]

    if wrong:
        raise ValueError(
            f"Connect refuses a contact flow with these block names: {', '.join(wrong)}. "
            "Use letters, digits, spaces and hyphens in a block name. If a block is named after an experience, rename the experience."
        )

    return content


# Where a flow finds what the agent gave as the reason for giving the call back.
REASON_ATTRIBUTE = "$.Lex.SessionAttributes.reason"
PROFILE_ID = f"{PROFILE_NAMESPACE}ProfileId"


def add_call_memory(
        content: str, function_arn: str, function_name: str, experience: str, attribute: str,
        ends: Sequence[str], escalates: str,
) -> str:
    """Make a rendered flow write down how a call ended, for the caller's
    next call.

    ``ends`` are the tools with which an agent gives a call back for good:
    the one that ends it and the one that passes the caller to a person
    (``escalates``). Where the flow branches on such a tool, it first invokes
    the function ``function_arn``, with the reason the agent gave, the
    profile the flow found for the caller and the caller's number, and then
    goes on as it did. It goes on the same when the function cannot be
    invoked: a call ends as it would have.

    A tool that transfers the caller to another flow is not the end of a
    call, and the flow it transfers to writes the call down when it ends.
    """
    flow = json.loads(content)
    checks = [
        action for action in flow["Actions"]
        if action["Type"] == "Compare" and action["Parameters"].get("ComparisonValue") == TOOL_ATTRIBUTE
    ]

    if len(checks) != 1:
        raise ValueError(
            f"A flow that remembers calls needs one block that branches on {TOOL_ATTRIBUTE}; "
            f"the contact flow template has {len(checks)}."
        )

    (check,) = checks
    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    place = metadata.get(check["Identifier"], {}).get("position", {"x": 0, "y": 0})
    branches = [branch for branch in check["Transitions"]["Conditions"] if branch["Condition"]["Operands"][0] in ends]

    if not branches:
        raise ValueError(
            f"A flow that remembers calls needs a branch for one of {', '.join(ends)} at least; "
            "the contact flow template has none."
        )

    for number, branch in enumerate(branches):
        tool = branch["Condition"]["Operands"][0]
        remember, then = f"Remember the {tool} call", branch["NextAction"]
        attributes = {
            "summary": REASON_ATTRIBUTE,
            "experience": experience,
            "ended_with": tool,
            "escalated_with": escalates,
            "profile_id": PROFILE_ID,
            "customer_address": DEFAULT_SESSION_DATA["customer_address"],
            "attribute": attribute,
        }

        flow["Actions"].append({
            "Parameters": {
                "LambdaFunctionARN": function_arn,
                # The caller has heard the agent's last words and waits for the line to drop.
                "InvocationTimeLimitSeconds": "5",
                "InvocationType": "SYNCHRONOUS",
                "LambdaInvocationAttributes": attributes,
                "ResponseValidation": {"ResponseType": "STRING_MAP"},
            },
            "Identifier": remember,
            "Type": "InvokeLambdaFunction",
            "Transitions": {"NextAction": then, "Errors": [{"NextAction": then, "ErrorType": "NoMatchingError"}]},
        })
        metadata[remember] = {
            "position": {"x": place["x"] + 300, "y": place["y"] + 220 * (number + 1)},
            "isFriendlyName": True,
            "parameters": {
                "LambdaFunctionARN": {"displayName": function_name},
                "LambdaInvocationAttributes": {name: {"useDynamic": True} for name, value in attributes.items() if value.startswith("$.")},
            },
            "dynamicMetadata": {name: value.startswith("$.") for name, value in attributes.items()},
        }
        branch["NextAction"] = remember

    return json.dumps(flow, indent=2, ensure_ascii=False)


def escalation_attributes(summary: ConnectPatternProps.EscalationSummary, experience: str) -> Tuple[Dict[str, str], Dict[str, str]]:
    """What a flow keeps of a call it passes to a person, as contact
    attributes: (what the agent gave the tool and who the agent was, what
    else the flow knows). Each maps the name of an attribute to where the
    flow finds its value."""
    said = {
        summary.PREFIX + name: TOOL_INPUT_NAMESPACE + name for name in (summary.REASON, *summary.INPUTS)
    }
    said[summary.ESCALATED_BY] = experience

    return said, {summary.attribute_of(label): reference for label, reference in summary.also.items()}


def add_escalation_summary(
        content: str, summary: ConnectPatternProps.EscalationSummary, summary_flow_arn: str, summary_flow_name: str,
        experience: str, escalates: str,
) -> str:
    """Make a rendered flow keep what its agent said of a call it passes to
    a person, and have the agent workspace show it to that person.

    Where the flow branches on the tool ``escalates``, it first copies what
    the agent gave the tool to attributes of the contact, with the name of
    the experience, then what else the summary shows (``summary.also``), and
    names the flow ``summary_flow_arn`` as the one the agent workspace runs
    when the call is offered to a person. Then it goes on as it did. It goes
    on the same when one of these blocks fails: the caller reaches the queue.

    A value the flow does not have (a caller without a customer profile has
    no name) is kept as an empty attribute, and the panel shows nothing for it.
    """
    flow = json.loads(content)
    checks = [
        action for action in flow["Actions"]
        if action["Type"] == "Compare" and action["Parameters"].get("ComparisonValue") == TOOL_ATTRIBUTE
    ]
    branches = [
        branch for check in checks for branch in check["Transitions"]["Conditions"] if branch["Condition"]["Operands"] == [escalates]
    ]

    if len(branches) != 1:
        raise ValueError(
            f"A flow with an escalation summary needs one branch for the tool {escalates} in a block that branches on "
            f"{TOOL_ATTRIBUTE}; the contact flow template has {len(branches)}."
        )

    (branch,) = branches
    said, also = escalation_attributes(summary, experience)
    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    place = metadata.get(checks[0]["Identifier"], {}).get("position", {"x": 0, "y": 0})
    noted = [("Note the escalation", said)] + ([("Note the customer", also)] if also else [])
    names = [name for name, _ in noted] + ["Set the agent screen", branch["NextAction"]]

    for number, (name, attributes) in enumerate(noted):
        dynamic = [attribute for attribute, value in attributes.items() if value.startswith("$.")]
        flow["Actions"].append({
            "Parameters": {"Attributes": attributes, "TargetContact": "Current"},
            "Identifier": name,
            "Type": "UpdateContactAttributes",
            "Transitions": {"NextAction": names[number + 1], "Errors": [{"NextAction": names[number + 1], "ErrorType": "NoMatchingError"}]},
        })
        metadata[name] = {
            "position": {"x": place["x"] + 300 * (number + 1), "y": place["y"] + 700},
            "isFriendlyName": True,
            "parameters": {"Attributes": {attribute: {"useDynamic": True} for attribute in dynamic}},
            "dynamicParams": dynamic,
        }

    flow["Actions"].append({
        "Parameters": {"EventHooks": {"DefaultAgentUI": summary_flow_arn}},
        "Identifier": names[-2],
        "Type": "UpdateContactEventHooks",
        "Transitions": {"NextAction": names[-1], "Errors": [{"NextAction": names[-1], "ErrorType": "NoMatchingError"}]},
    })
    metadata[names[-2]] = {
        "position": {"x": place["x"] + 300 * (len(noted) + 1), "y": place["y"] + 700},
        "isFriendlyName": True,
        "parameters": {"EventHooks": {"DefaultAgentUI": {"displayName": summary_flow_name}}},
        "contactFlow": {"text": summary_flow_name, "id": summary_flow_arn},
    }
    branch["NextAction"] = names[0]

    return json.dumps(flow, indent=2, ensure_ascii=False)


def escalation_summary_view(summary: ConnectPatternProps.EscalationSummary) -> dict:
    """What the Detail view is given to show the summary of a call: a bar
    with what is read at a glance, the agent's summary as the text of the
    page, and a list with the reason and whatever else the flow knows.

    Each value is read from an attribute of the contact. A plain text section
    is left out on purpose: the workspace shows it in a font of its own."""
    def attribute(name):
        return ATTRIBUTE_NAMESPACE + name

    return {
        "Heading": summary.heading,
        "Description": attribute(summary.PREFIX + "summary"),
        "AttributeBar": [
            {"Label": summary.labels["customer_intent"], "Value": attribute(summary.PREFIX + "customer_intent")},
            {"Label": summary.labels["sentiment"], "Value": attribute(summary.PREFIX + "sentiment")},
            {"Label": summary.labels["experience"], "Value": attribute(summary.ESCALATED_BY)},
        ],
        "Sections": [{"Items": [
            {"Label": summary.labels["reason"], "Value": attribute(summary.PREFIX + summary.REASON)},
            *({"Label": label, "Value": attribute(summary.attribute_of(label))} for label in summary.also),
        ]}],
    }


def escalation_summary_content(summary: ConnectPatternProps.EscalationSummary, name: str, partition: str, region: str) -> str:
    """The flow that shows the summary of a call, as Connect takes it."""
    return render_flow_template(ESCALATION_SUMMARY_FLOW_PATH.read_text(), {
        "CONTACT_FLOW_NAME": name,
        "VIEW_ARN": f"arn:{partition}:connect:{region}:aws:{DETAIL_VIEW}",
        "SECONDS": str(summary.seconds),
        "VIEW_DATA": escalation_summary_view(summary),
    })


def create_escalation_summary_flow(
        scope: Construct,
        instance: ConnectInstance,
        summary: ConnectPatternProps.EscalationSummary,
        name: str,
) -> connect.CfnContactFlow:
    """What the agent workspace shows the person a call is offered to: one
    panel, the summary of the call, for as long as ``summary.seconds``.

    The flows of the experiences name this flow as the one to run when a
    call they pass on reaches a person ("default flow for agent UI").
    Connect runs it as a contact of its own, which has a copy of the
    attributes of the call: that is where the panel reads from.
    """
    content = escalation_summary_content(summary, name, Aws.PARTITION, Stack.of(scope).region)

    flow = connect.CfnContactFlow(
        scope, "EscalationSummaryFlow",
        description=content_fingerprint(Stack.of(scope), content),
        instance_arn=instance.attr_arn,
        name=name,
        content=content,
        type="CONTACT_FLOW",
        state="ACTIVE",
    )

    depend_on_instance(instance, flow)

    return flow


def add_known_callers(content: str, name: str, flow_arn: str, field: str) -> str:
    """Make a rendered flow hand the callers it knows to another flow, before
    it says anything.

    The flow then looks the caller up first of all. A caller whose customer
    profile has a number in ``field`` is handed to the flow ``flow_arn``
    (of the experience ``name``), which answers them as its own caller, with
    its welcome prompt. Anyone else is answered here as before: a caller
    with no profile or with several, one whose profile has nothing in that
    field, and also one who could not be looked up or could not be handed on.

    A flow can tell that a field holds a number, not that it holds anything
    at all: the branch is "at least 1".
    """
    flow = json.loads(content)
    by_id = {action["Identifier"]: action for action in flow["Actions"]}
    look_ups = [action for action in flow["Actions"] if action["Type"] == "GetCustomerProfile"]
    start = by_id[flow["StartAction"]]

    if len(look_ups) != 1:
        raise ValueError(
            f"A flow that hands known callers on needs one block that looks the caller up in "
            f"Customer Profiles; the contact flow template has {len(look_ups)}."
        )

    (look_up,) = look_ups
    found_one = look_up["Transitions"]["NextAction"]

    if start["Transitions"].get("NextAction") == look_up["Identifier"]:
        answered_here = found_one
    else:
        # The look-up moves to the start of the flow: a caller who is handed
        # on does not wait for what this flow would do for a caller of its own.
        leading_to_it = [
            action for action in flow["Actions"]
            if action.get("Transitions", {}).get("NextAction") == look_up["Identifier"]
        ]

        if len(leading_to_it) != 1 or not start["Transitions"].get("NextAction"):
            raise ValueError("The contact flow template does not reach its look-up of the caller in one way.")

        answered_here = start["Transitions"]["NextAction"]
        start["Transitions"]["NextAction"] = look_up["Identifier"]
        leading_to_it[0]["Transitions"]["NextAction"] = found_one

    check, send = "Check known caller", f"Send known caller to {name}"

    look_up["Parameters"]["ProfileResponseData"] = sorted({*look_up["Parameters"]["ProfileResponseData"], field})
    look_up["Transitions"] = {
        "NextAction": check,
        "Errors": [
            {"NextAction": answered_here, "ErrorType": error["ErrorType"]} for error in look_up["Transitions"]["Errors"]
        ],
    }

    flow["Actions"].append({
        "Parameters": {"ComparisonValue": f"{PROFILE_NAMESPACE}{field}"},
        "Identifier": check,
        "Type": "Compare",
        "Transitions": {
            "NextAction": answered_here,
            "Conditions": [{"NextAction": send, "Condition": {"Operator": "NumberGreaterOrEqualTo", "Operands": ["1"]}}],
            "Errors": [{"NextAction": answered_here, "ErrorType": "NoMatchingCondition"}],
        },
    })
    flow["Actions"].append({
        "Parameters": {"ContactFlowId": flow_arn},
        "Identifier": send,
        "Type": "TransferToFlow",
        # A caller who cannot be handed on is answered here.
        "Transitions": {"NextAction": answered_here, "Errors": [{"NextAction": answered_here, "ErrorType": "NoMatchingError"}]},
    })

    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    place = metadata.get(look_up["Identifier"], {}).get("position", {"x": 0, "y": 0})

    metadata[check] = {
        "position": {"x": place["x"], "y": place["y"] - 420},
        "isFriendlyName": True,
        "conditions": [],
        "conditionMetadata": [{
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"known-caller:{field}")),
            "operator": {"name": "Is greater or equal", "value": "NumberGreaterOrEqualTo", "shortDisplay": ">="},
            "value": "1",
        }],
    }
    metadata[send] = {
        "position": {"x": place["x"] + 290, "y": place["y"] - 420},
        "isFriendlyName": True,
        "parameters": {"ContactFlowId": {"displayName": name}},
        "contactFlow": {"text": name, "id": flow_arn},
    }

    return json.dumps(flow, indent=2, ensure_ascii=False)


# The block with which a flow puts the customer it found on its contact.
CUSTOMER_BLOCK = "Set customer"


def put_customer_on_contact(content: str, required: bool = False) -> str:
    """Make a rendered flow put the customer on its contact: once its look-up
    has found the caller's customer profile, the flow sets that profile as
    the customer of the contact.

    Connect reads what it has on record about a customer for the contact's
    customer: the business context of an AI agent is the case (see
    ``agents.py``). The look-up itself finds the profile and does not put it
    on the contact (seen on calls), so an agent would be given nothing.

    The block comes straight after the look-up, on the branch on which one
    profile was found, so before the flow connects its agent. A caller with
    no profile, or with several, does not reach it. A block that fails does
    not stop the call: the flow goes on as if it were not there.

    A flow that does not look its caller up is left as it is, unless the
    customer is ``required`` on the contact.
    """
    flow = json.loads(content)
    look_ups = [action for action in flow["Actions"] if action["Type"] == "GetCustomerProfile"]

    if not look_ups and not required:
        return content

    if len(look_ups) != 1:
        raise ValueError(
            f"A flow that puts the customer on its contact needs one block that looks the caller up in "
            f"Customer Profiles; the contact flow template has {len(look_ups)}."
        )

    (look_up,) = look_ups
    then = look_up["Transitions"]["NextAction"]
    look_up["Transitions"]["NextAction"] = CUSTOMER_BLOCK

    flow["Actions"].append({
        "Parameters": {"CustomerId": PROFILE_ID},
        "Identifier": CUSTOMER_BLOCK,
        "Type": "UpdateContactData",
        "Transitions": {"NextAction": then, "Errors": [{"NextAction": then, "ErrorType": "NoMatchingError"}]},
    })

    metadata = flow.setdefault("Metadata", {}).setdefault("ActionMetadata", {})
    place = metadata.get(look_up["Identifier"], {}).get("position", {"x": 0, "y": 0})
    metadata[CUSTOMER_BLOCK] = {"position": {"x": place["x"] + 140, "y": place["y"] - 210}, "isFriendlyName": True}

    return json.dumps(flow, indent=2, ensure_ascii=False)


def content_fingerprint(stack: Stack, content: str) -> str:
    """Short hash of a flow's content, the same on every synth.

    The content holds references to other resources, whose text form changes
    from one synth to the next, so they are resolved before hashing.
    """
    resolved = json.dumps(stack.resolve(content), sort_keys=True)

    return hashlib.sha256(resolved.encode()).hexdigest()[:8]


def create_queue_hold_flow(
        scope: Construct,
        instance: ConnectInstance,
        name: str,
        prompt_arn: str,
        prompt_name: str,
) -> connect.CfnContactFlow:
    """What a caller hears while waiting in a queue: one prompt, in a loop.

    Without it a queued contact runs the customer queue flow every instance
    comes with, whose spoken message is in English whatever language the
    caller and the agent were speaking. This flow is that one without the
    message: the same single block, with the audio only.
    """
    content = render_flow_template(QUEUE_HOLD_FLOW_PATH.read_text(), {
        "CONTACT_FLOW_NAME": name,
        "HOLD_PROMPT_ARN": prompt_arn,
        "HOLD_PROMPT_NAME": prompt_name,
    })

    flow = connect.CfnContactFlow(
        scope, "EscalationHoldFlow",
        description=content_fingerprint(Stack.of(scope), content),
        instance_arn=instance.attr_arn,
        name=name,
        content=content,
        type="CUSTOMER_QUEUE",
        state="ACTIVE",
    )

    depend_on_instance(instance, flow)

    return flow
