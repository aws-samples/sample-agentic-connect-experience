"""Contact flows built from a JSON template with placeholders.

A template is a flow exported from the flow designer in which the ARNs and IDs
of one deployment were replaced by placeholders. Two forms are used:

- ``${NAME}`` inside a JSON string, replaced by a text value;
- ``"${NAME}"`` as a whole JSON value (quotes included), replaced by an object.

The placeholders an ``Experience`` fills in are listed in ``experience.py``.

The pattern ships one template, the agentic voice flow: it finds the caller's
country, loads their language row, sets the voice, greets, and lets the AI
agent hold the conversation until the agent ends it or escalates to the queue.
"""

import hashlib
import json
import re
from typing import Any, Mapping, Union

from aws_cdk import Stack

from ._common import ASSETS_PATH
from .voice import LANG_CONFIG_QUERY

AGENTIC_VOICE_FLOW_PATH = ASSETS_PATH / "flows" / "agentic_voice.json"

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
