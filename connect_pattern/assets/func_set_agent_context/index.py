"""Custom resource that gives an AI agent its business context, and gives it
back whenever a deployment changes the agent.

Business context is what Connect reads from its own records for an agent
before the model is asked anything: the customer profile of the contact, for
one. An agent names the sources it wants in its configuration.

CloudFormation cannot write that part of an agent's configuration. And when
it updates the agent, it sends a configuration without it, which takes the
context away: Connect keeps what the last update said (seen in an account).
So this resource reads the agent as it is saved, adds the context, and saves
it again, and it runs again whenever the agent changes.

It talks to Connect without the SDK's knowledge of the API: it signs its two
requests itself, and what it reads and writes is the JSON that Connect sends
and takes. The SDK that Lambda ships is older than this part of the API. It
refuses a configuration that has a context in it ("Unknown parameter", seen
in a deployment). And an SDK only hands over the parts of an agent it knows:
whatever it does not know would be missing from what is saved again, and
gone from the agent.

Properties: AssistantId, AgentId (with or without a qualifier), and Context:
the context configuration of the agent as JSON text. CloudFormation hands
every number over as text, and Connect does not take a text where a number
belongs. Any other property only says that the agent has changed.
"""

import json
import time
import urllib.parse
import uuid

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import BotoCoreError
from botocore.httpsession import URLLib3Session

# Whose credentials sign the requests, and whose Region they go to.
session = boto3.Session()

ORCHESTRATION = "orchestrationAIAgentConfiguration"
CONTEXT = "contextConfiguration"

# Worth another try: an agent that CloudFormation has just saved may still be
# busy, and a permission granted in the same deployment takes a few seconds
# to apply.
NOT_NOW = ("ConflictException", "ThrottlingException", "AccessDeniedException")
ATTEMPTS = 6
SECONDS_BETWEEN_ATTEMPTS = 5
SECONDS_TO_ANSWER = 20


class Refused(Exception):
    """Connect did not do what it was asked. ``code`` is the kind of error it
    answered with ("AccessDeniedException")."""

    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


def transport(method, path, body=None):
    """One request to the API of Connect AI agents, and its answer: both are
    the JSON that goes over the wire, whatever the SDK knows of it. The SDK
    is asked where the API is and what its requests are signed for, and it
    sends the request the way it sends its own."""
    client = session.client("qconnect")
    data = None if body is None else json.dumps(body).encode()
    request = AWSRequest(method=method, url=client.meta.endpoint_url + path, data=data, headers={"Content-Type": "application/json"})
    SigV4Auth(
        session.get_credentials().get_frozen_credentials(), client.meta.service_model.signing_name, client.meta.region_name,
    ).add_auth(request)
    answer = URLLib3Session(timeout=SECONDS_TO_ANSWER).send(request.prepare())
    text = answer.content.decode("utf-8", "replace")

    try:
        said = json.loads(text or "{}")
    except ValueError:
        said = {}

    if answer.status_code < 300:
        return said

    # "AccessDeniedException:http://internal.amazon.com/coral/..." in the header, or "...#AccessDeniedException" in the body.
    code = (answer.headers.get("x-amzn-ErrorType") or said.get("__type") or f"HTTP {answer.status_code}").split(":")[0].split("#")[-1]

    raise Refused(code, said.get("message") or said.get("Message") or text)


def agent_id_of(agent):
    """The ID of an agent, from its ID or ARN as CloudFormation gives them
    (``<agent ID>``, ``<agent ID>:$LATEST``, ``…/<agent ID>:$LATEST``)."""
    return agent.rsplit("/", 1)[-1].split(":")[0]


def path_of(assistant_id, agent_id):
    """Where the API has an agent: read with GET, saved with POST."""
    return f"/assistants/{urllib.parse.quote(assistant_id, safe='')}/aiagents/{urllib.parse.quote(agent_id, safe='')}"


def set_context(assistant_id, agent_id, context):
    """Save the agent with ``context``, or with None without any. Everything
    else of the agent is saved as it was read. Returns whether the agent had
    to be saved: one that has that context already is left alone."""
    agent = transport("GET", path_of(assistant_id, agent_id))["aiAgent"]
    configuration = agent["configuration"]

    if ORCHESTRATION not in configuration:
        raise ValueError(f"Agent {agent_id} is not an orchestration agent: only those have business context.")

    if configuration[ORCHESTRATION].get(CONTEXT) == context:
        return False

    if context:
        configuration[ORCHESTRATION][CONTEXT] = context
    else:
        configuration[ORCHESTRATION].pop(CONTEXT, None)

    # What an update takes: how visible the agent is, what it is made of, and its description when it has one.
    update = {"clientToken": str(uuid.uuid4()), "visibilityStatus": agent["visibilityStatus"], "configuration": configuration}

    if agent.get("description"):
        update["description"] = agent["description"]

    transport("POST", path_of(assistant_id, agent_id), update)

    return True


def handler(event, context):
    properties = event["ResourceProperties"]
    assistant_id, agent_id = properties["AssistantId"], agent_id_of(properties["AgentId"])
    # Says whose context this resource holds.
    physical_id = f"{assistant_id}/{agent_id}/context"

    if event["RequestType"] == "Delete":
        # Only what this resource holds is taken away: when the resource was
        # replaced, the one that took its place has set the context of the
        # same agent, and that must stay. And never a failure: an agent that
        # is gone has no context left, and a failure here would leave a
        # deployment that cannot roll back or a stack that cannot be deleted.
        if event["PhysicalResourceId"] == physical_id:
            try:
                changed = set_context(assistant_id, agent_id, None)
                print(f"Agent {agent_id}: " + ("its business context was taken away" if changed else "it had no business context"))
            except (Refused, BotoCoreError, OSError, ValueError, KeyError) as error:
                print(f"Nothing taken from agent {agent_id}: {error}")

        return {"PhysicalResourceId": event["PhysicalResourceId"]}

    wanted = json.loads(properties["Context"])

    for attempt in range(ATTEMPTS):
        try:
            changed = set_context(assistant_id, agent_id, wanted)
            break
        except Refused as error:
            print(f"Giving agent {agent_id} its business context failed: {error}")

            if error.code not in NOT_NOW or attempt == ATTEMPTS - 1:
                raise

            time.sleep(SECONDS_BETWEEN_ATTEMPTS)

    print(f"Agent {agent_id}: " + ("its business context was set" if changed else "it has its business context already"))

    return {"PhysicalResourceId": physical_id}
