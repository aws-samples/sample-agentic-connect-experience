"""Custom resource that attaches a security profile to an AI agent, or to one
published version of it.

Connect keeps the security profiles of an agent apart by ARN, and looks under
a different ARN depending on how the agent is reached:

- an agent a contact flow calls: under the ARN without a qualifier
  (``…/<agent ID>``);
- an agent that another agent hands a conversation to: under the ARN of the
  published version the hand-off names (``…/<agent ID>:<version number>``).

CloudFormation cannot attach a security profile to an AI agent at all.

Properties: InstanceId, AgentArn (with any qualifier, or none),
SecurityProfileId, and VersionNumber to attach the profile to that version.
Returns: EntityArn, the ARN the profile was attached to; and with a version,
AgentVersion, which is how a hand-off names the agent
(``<agent ID>:<version number>``).
"""

import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

connect = boto3.client("connect")

# Worth another try: a version published a moment ago may not be known to
# Connect yet, the profiles of an agent are changed one request at a time, and
# a permission granted in the same deployment takes a few seconds to apply.
NOT_NOW = (
    "ResourceNotFoundException",
    "ResourceConflictException",
    "ConditionalOperationFailedException",
    "AccessDeniedException",
)
ATTEMPTS = 6
SECONDS_BETWEEN_ATTEMPTS = 5


def entity(agent_arn, version_number=None):
    """The ARN to attach the profile to, and how a hand-off names it.

    CloudFormation gives the ARN of an agent with a qualifier
    (``…/<agent ID>:$LATEST``). The ARN of a version has the version number
    where that qualifier is: adding the number after it is not an ARN Connect
    accepts ("Invalid parameters for GetAiAgent").
    """
    path, _, last = agent_arn.rpartition("/")
    agent_id = last.split(":")[0]

    if version_number in (None, ""):
        return f"{path}/{agent_id}", None

    # CloudFormation hands a number over as text, written "1" or "1.0".
    version = int(float(version_number))

    return f"{path}/{agent_id}:{version}", f"{agent_id}:{version}"


def has_profile(instance_id, entity_arn, profile_id):
    """Whether the profile is already there. Not being able to tell counts as no."""
    try:
        parameters = {"InstanceId": instance_id, "EntityType": "AI_AGENT", "EntityArn": entity_arn}

        while True:
            page = connect.list_entity_security_profiles(**parameters)

            if any(profile["Id"] == profile_id for profile in page.get("SecurityProfiles", [])):
                return True

            if not page.get("NextToken"):
                return False

            parameters["NextToken"] = page["NextToken"]
    except (ClientError, BotoCoreError) as error:   # only a shortcut: attaching it still decides
        print(f"Could not list the security profiles of {entity_arn}: {error}")

        return False


def associate(instance_id, entity_arn, profile_id):
    if has_profile(instance_id, entity_arn, profile_id):
        print(f"{entity_arn} already has security profile {profile_id}")
        return

    for attempt in range(ATTEMPTS):
        try:
            connect.associate_security_profiles(
                InstanceId=instance_id,
                EntityType="AI_AGENT",
                EntityArn=entity_arn,
                SecurityProfiles=[{"Id": profile_id}],
            )

            print(f"Attached security profile {profile_id} to {entity_arn}")
            return
        except ClientError as error:
            print(f"Attaching security profile {profile_id} to {entity_arn} failed: {error}")

            # Refused because it was already there: that is what was asked for.
            if has_profile(instance_id, entity_arn, profile_id):
                return

            if error.response["Error"]["Code"] not in NOT_NOW or attempt == ATTEMPTS - 1:
                raise

            time.sleep(SECONDS_BETWEEN_ATTEMPTS)


def disassociate(instance_id, entity_arn, profile_id):
    """Never fails: there is nothing to undo when the association was not
    made or the version is gone, and a failure here would leave a deployment
    that cannot roll back or a stack that cannot be deleted."""
    try:
        connect.disassociate_security_profiles(
            InstanceId=instance_id,
            EntityType="AI_AGENT",
            EntityArn=entity_arn,
            SecurityProfiles=[{"Id": profile_id}],
        )

        print(f"Removed security profile {profile_id} from {entity_arn}")
    except ClientError as error:
        print(f"Nothing removed from {entity_arn}: {error}")


def handler(event, context):
    properties = event["ResourceProperties"]
    instance_id = properties["InstanceId"]

    if event["RequestType"] == "Delete":
        physical_id = event["PhysicalResourceId"]

        # The ID given below says what was attached to what. Any other ID
        # means nothing was attached, and there is nothing to undo.
        if physical_id.startswith("arn:") and "/" in physical_id:
            entity_arn, profile_id = physical_id.rsplit("/", 1)
            disassociate(instance_id, entity_arn, profile_id)

        return {"PhysicalResourceId": physical_id}

    profile_id = properties["SecurityProfileId"]
    entity_arn, agent_version = entity(properties["AgentArn"], properties.get("VersionNumber"))

    associate(instance_id, entity_arn, profile_id)

    data = {"EntityArn": entity_arn}

    if agent_version:
        data["AgentVersion"] = agent_version

    # Another version, or another profile, is another association:
    # CloudFormation then deletes the one before, which takes the profile off
    # the old version once nothing names it any more.
    return {"PhysicalResourceId": f"{entity_arn}/{profile_id}", "Data": data}
