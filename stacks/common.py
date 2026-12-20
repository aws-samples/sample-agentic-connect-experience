"""Settings shared by the stacks of the sample."""

import json
from pathlib import Path

from aws_cdk import aws_lambda as _lambda

from connect_pattern import ConnectPatternProps
from connect_pattern.contact_flows import DEFAULT_SESSION_DATA

# One folder of content per experience: prompt, language rows, tools, documents.
ASSETS_PATH = Path(__file__).parent.parent / "assets"

# The model every agent of the sample runs on: a small, fast one, because on
# a call the caller waits for every answer. Two things about it:
# - Connect does not save a prompt for it that ends with the opening of a
#   spoken message, as the prompts of the sample do. ``Experience`` leaves
#   that ending out for such a model.
# - A prompt must not ask it for reasoning written out in tags such as
#   <thinking>: the model declines, and the agent answers with an error.
AGENT_MODEL_ID = "us.anthropic.claude-haiku-5-5"
TIME_ZONE = "Europe/Madrid"

LAMBDA_RUNTIME = _lambda.Runtime.PYTHON_3_14
LAMBDA_ARCHITECTURE = _lambda.Architecture.ARM_64

# The sample remembers each customer's last call: when it was, which
# experience took it, and what the agent wrote down as it ended. The shared
# stack switches it on, and the flows give it to the agents as "last_call".
CALL_MEMORY = ConnectPatternProps.CallMemory()

# What the flows of the sample give their agents as {{$.Custom.<name>}}
# variables: what every flow of the pattern gives (the caller's language and
# number), two fields of the customer profile the flow finds for the
# caller's number, and the customer's last call. A caller who has not signed
# up has none of the three: the variables then read "(none)".
SESSION_DATA = {
    **DEFAULT_SESSION_DATA,
    "account_number": "$.Customer.AccountNumber",
    "customer_name": "$.Customer.FirstName",
    "last_call": CALL_MEMORY.reference,
}
SESSION_VARIABLES = tuple(SESSION_DATA)

# What the person who takes a call from an agent of the sample is shown about
# it, in the agent workspace: what the agent says of the call as it passes it
# on (what the customer wants, a summary, their mood, why a person), and what
# the flow knows of the caller. The shared stack switches it on.
ESCALATION_SUMMARY = ConnectPatternProps.EscalationSummary(
    also={
        "Customer": SESSION_DATA["customer_name"],
        "Account": SESSION_DATA["account_number"],
        "Last call": CALL_MEMORY.reference,
    },
)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())
