"""Contact flows built from a JSON template with placeholders.

A template is a flow exported from the flow designer in which the ARNs and IDs
of one deployment were replaced by placeholders. Two forms are used:

- ``${NAME}`` inside a JSON string, replaced by a text value;
- ``"${NAME}"`` as a whole JSON value (quotes included), replaced by an object.

The placeholders an ``Experience`` fills in are listed in ``experience.py``.

The pattern ships two templates:

- the agentic voice flow: it finds the caller's country, loads their language
  row, sets the voice, greets, and lets the AI agent hold the conversation
  until the agent ends it or escalates to the queue;
- the queue hold flow: what a caller hears while waiting for a person.
"""

import hashlib
import json
import re
import uuid
from typing import Any, List, Mapping, Sequence, Tuple, Union

from aws_cdk import Stack, aws_connect as connect
from constructs import Construct

from ._common import ASSETS_PATH
from .instance import ConnectInstance, depend_on_instance
from .voice import LANG_CONFIG_QUERY

AGENTIC_VOICE_FLOW_PATH = ASSETS_PATH / "flows" / "agentic_voice.json"
QUEUE_HOLD_FLOW_PATH = ASSETS_PATH / "flows" / "queue_hold.json"

# What a prompt reads as {{$.Custom.<key>}} unless a flow sets its own session data.
DEFAULT_SESSION_DATA = {
    "language_name": f"$.DataTables.{LANG_CONFIG_QUERY}.language_name",
    "customer_address": "$.CustomerEndpoint.Address",
}

# Where a flow finds the tool with which the agent gave the contact back.
TOOL_ATTRIBUTE = "$.Lex.SessionAttributes.Tool"

# Contact attribute a flow sets to "true" before it transfers its caller to
# the flow of another experience. That flow then greets the caller with the
# transfer prompt of its language row instead of the welcome prompt.
TRANSFERRED_ATTRIBUTE = "transferred"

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
