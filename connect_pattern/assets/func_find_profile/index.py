"""Custom resource that finds, by its name, something a Connect instance is
created with: a security profile, a routing profile or a prompt.

CloudFormation can create a Connect user, but the user needs the ARN of a
security profile and of a routing profile; a queue flow needs the ARN of the
audio it plays. The ones every instance is created with ("Admin", "Basic
Routing Profile", "Music_Pop_ThisAndThatIsLife_Inst.wav") have no fixed ARN:
they have to be listed and picked by name.

Properties: InstanceId, Kind ("SecurityProfile", "RoutingProfile" or "Prompt"), Name.
Returns: Arn.
"""

import time

import boto3
from botocore.exceptions import ClientError

connect = boto3.client("connect")

# Kind -> (operation that lists them, key of the list in its response)
KINDS = {
    "SecurityProfile": ("list_security_profiles", "SecurityProfileSummaryList"),
    "RoutingProfile": ("list_routing_profiles", "RoutingProfileSummaryList"),
    "Prompt": ("list_prompts", "PromptSummaryList"),
}

# Tried again for a short while, in case the instance was created, or the
# permission to list was granted, a moment ago.
ATTEMPTS = 6
SECONDS_BETWEEN_ATTEMPTS = 5


def list_names(instance_id, kind):
    """Name -> ARN of everything the instance has of that kind."""
    operation, key = KINDS[kind]

    return {
        item["Name"]: item["Arn"]
        for page in connect.get_paginator(operation).paginate(InstanceId=instance_id)
        for item in page[key]
    }


def handler(event, context):
    if event["RequestType"] == "Delete":
        return {"PhysicalResourceId": event["PhysicalResourceId"]}

    properties = event["ResourceProperties"]
    instance_id, kind, name = properties["InstanceId"], properties["Kind"], properties["Name"]

    found = {}

    for attempt in range(ATTEMPTS):
        last_attempt = attempt == ATTEMPTS - 1

        try:
            found = list_names(instance_id, kind)
        except ClientError as error:
            # A permission added in the same deployment takes a few seconds to apply.
            if error.response["Error"]["Code"] != "AccessDeniedException" or last_attempt:
                raise

        if name in found:
            return {"PhysicalResourceId": found[name], "Data": {"Arn": found[name]}}

        if not last_attempt:
            time.sleep(SECONDS_BETWEEN_ATTEMPTS)

    # The names that do exist, so the right one can be picked without a search.
    raise RuntimeError(
        f"Instance {instance_id} has no {kind} called '{name}'. It has: {', '.join(sorted(found)) or 'none'}."
    )
