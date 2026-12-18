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
from typing import Any, Mapping, Union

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

_PLACEHOLDER = re.compile(r"\$\{[A-Z0-9_]+\}")


def render_flow_template(template: str, values: Mapping[str, Union[str, Mapping[str, Any]]]) -> str:
    """Replace the placeholders of ``template``. ``values`` maps a placeholder
    name (without ``${}``) to a string, or to a mapping for object placeholders."""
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
