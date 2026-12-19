#!/usr/bin/env python3
"""Why did the AI agent fail on a call? This script only reads; it changes nothing.

    python scripts/diagnose_call.py                        # the last call
    python scripts/diagnose_call.py --contact-id <id>      # a given call
    python scripts/diagnose_call.py --query "charger is offline"

It looks at five things, and says what looks wrong at the end:

1. the knowledge bases of the assistant: status, ingestion, documents;
2. a search of each knowledge base, made with your own credentials;
3. every AI agent: its tools next to the tools of the agents AWS ships with
   the assistant (the ID of a built-in tool is not documented: theirs is the
   one that works), the knowledge base its Retrieve tool points to,
   and the security profiles Connect lists for the agent under each of its
   ARNs: without a qualifier (where Connect looks when the agent calls a
   tool), as last saved ($LATEST, which is what a call runs) and for each
   published version, with the CloudTrail record of versions published and
   profiles attached;
4. the call: what the agent did step by step (its trace) and the errors,
   and every call AWS recorded in the seconds around a failed step
   (CloudTrail): which service was asked what, by which role, and what failed;
5. the same call in the contact flow log: the flows and blocks that ran, and
   what the caller was told;
6. the role the Lex bot runs as (the agent's turns are sent with it) and what
   it is allowed to do, next to the role Connect itself keeps for Lex bots;
7. how assistants and knowledge bases were wired to the instance in every
   deployment CloudTrail still remembers (90 days): what was created in which
   order, and what Connect tagged by itself. A deployment that worked can be
   compared with one that does not.

Everything it reads is also written to ``diagnosis.json`` (in the folder you
run it from). That file holds the conversation and the caller's phone number:
keep it out of version control.

It needs the AWS credentials you deploy with, and a recent boto3.
"""

import argparse
import datetime
import json
import sys
import urllib.parse

import boto3
from botocore.exceptions import BotoCoreError, ClientError

DEFAULT_INSTANCE_ALIAS = "agentic-connect-experience"
DEFAULT_QUERY = "The charger does not connect to the internet"

# Connect tags the assistant when the instance is associated with it; its
# service-linked role may only use AI agent resources that carry this tag.
CONNECT_TAG = ("AmazonConnectEnabled", "True")
# Built-in tools ("Amazon Connect" in the agent designer) have IDs that start like this.
BUILT_IN_TOOLS = "aws_service__"
RETRIEVE_PERMISSION = "Wisdom.View"
DEFAULT_QUEUE_FLOW = "Default customer queue"
# What a tool call fails with when Connect finds no security profile for the
# agent. It looks under the agent's ARN without a qualifier: a profile under
# "…:$LATEST" or under a version is not found (seen in an account, where the
# same agent could search the knowledge base with the profile in one place
# and not with it in the other).
ENTITY_ERROR = "Target entity not found"
# What a tool call fails with after one agent handed the conversation to
# another, and what was missing each time it was seen in an account.
HANDOFF_ERRORS = {
    "could not obtain an authorization token for the AI agent": (
        "the agent that was handed the conversation has no security profile on the ARN of the version the "
        "hand-off names (…/<agent ID>:<version number>). A profile on the agent itself is not looked at then."
    ),
    "Tool is not allowed": (
        "the security profiles of the agent that handed the conversation over do not allow the tool the other "
        "agent called. They are checked as well as the profile of the agent that calls the tool."
    ),
}
# The calls that wire an assistant and its knowledge bases to an instance.
WIRING_EVENTS = ("CreateAssistant", "CreateKnowledgeBase", "CreateAssistantAssociation", "CreateIntegrationAssociation")
# The calls that publish a version and attach or remove a security profile.
VERSION_PUBLISHED = "CreateAIAgentVersion"
PROFILE_EVENTS = ("AssociateSecurityProfiles", "DisassociateSecurityProfiles")
EARLIEST = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


class Report:
    """What is printed, what looks wrong, and everything that was read."""

    def __init__(self):
        self.findings = []
        self.raw = {}

    def section(self, title):
        print(f"\n== {title}")

    def line(self, text=""):
        print(f"   {text}")

    def finding(self, text):
        self.findings.append(text)
        print(f"   !! {text}")

    def attempt(self, what, call, *args, **kwargs):
        """Run one check. A check that fails is reported and the rest go on."""
        try:
            return call(*args, **kwargs)
        except (ClientError, BotoCoreError) as error:
            self.finding(f"Could not {what}: {error}")
        except AttributeError as error:
            # Most likely an operation this version of boto3 does not know yet.
            self.finding(f"Could not {what}: {error}. If boto3 is old, upgrade it (pip install -U boto3).")
        except Exception as error:  # a diagnosis goes on with what it can still read
            self.finding(f"Could not {what}: {type(error).__name__}: {error}")

        return None


def pages(client, operation, key, **parameters):
    """Every item of a paginated operation."""
    for page in client.get_paginator(operation).paginate(**parameters):
        yield from page.get(key, [])


def short(value, length=300):
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    text = " ".join(text.split())

    return text if len(text) <= length else f"{text[:length]}…"


def has_connect_tag(tags):
    return (tags or {}).get(CONNECT_TAG[0]) == CONNECT_TAG[1]


def last_part(arn):
    return arn.rsplit("/", 1)[-1]


# -- the instance and its assistant -------------------------------------------

def find_instance(report, connect, alias_prefix):
    report.section("Instance")

    instances = list(pages(connect, "list_instances", "InstanceSummaryList"))
    matching = [i for i in instances if i.get("InstanceAlias", "").startswith(alias_prefix)]

    if not matching:
        aliases = ", ".join(sorted(i.get("InstanceAlias", "?") for i in instances)) or "none"
        sys.exit(f"No instance whose alias starts with '{alias_prefix}'. Instances here: {aliases}.")

    instance = max(matching, key=lambda i: i["CreatedTime"])
    report.raw["instance"] = instance
    report.line(f"{instance['InstanceAlias']}  ({instance['Id']})")

    if len(matching) > 1:
        report.line(f"{len(matching)} instances match; this is the newest. Use --instance to pick another.")

    return instance


def customer_profiles_domain(instance):
    """How the pattern names the Customer Profiles domain of its instance."""
    return f"amazon-connect-{instance['InstanceAlias']}-domain"


def find_assistant(report, connect, qconnect, instance_id):
    report.section("Assistant")

    associations = list(pages(
        connect, "list_integration_associations", "IntegrationAssociationSummaryList",
        InstanceId=instance_id, IntegrationType="WISDOM_ASSISTANT",
    ))

    if not associations:
        report.finding("The instance has no assistant: nothing can answer.")
        return None

    assistant_id = last_part(associations[0]["IntegrationArn"])
    assistant = qconnect.get_assistant(assistantId=assistant_id)["assistant"]
    report.raw["assistant"] = assistant

    report.line(f"{assistant['name']}  ({assistant_id})  status {assistant['status']}")
    report.line(f"tags: {assistant.get('tags') or {}}")

    if not has_connect_tag(assistant.get("tags")):
        report.finding(f"The assistant has no tag {CONNECT_TAG[0]}={CONNECT_TAG[1]}.")

    return assistant


def check_integrations(report, connect, instance_id):
    """Everything the instance is integrated with. The Connect console
    associates a knowledge base with the instance when it creates one."""
    report.section("What the instance is integrated with")

    integrations = list(pages(
        connect, "list_integration_associations", "IntegrationAssociationSummaryList",
        InstanceId=instance_id,
    ))

    report.raw["integrations"] = integrations

    for integration in integrations:
        report.line(f"{integration.get('IntegrationType')}  {integration.get('IntegrationArn')}")

    associated = {
        integration["IntegrationArn"] for integration in integrations
        if integration.get("IntegrationType") == "WISDOM_KNOWLEDGE_BASE"
    }

    for entry in report.raw.get("knowledge_bases", []):
        knowledge_base = entry.get("knowledge_base")

        if knowledge_base:
            answer = "yes" if knowledge_base["knowledgeBaseArn"] in associated else "NO"
            report.line(f"knowledge base '{knowledge_base['name']}' associated with the instance: {answer}; "
                        f"tagged {CONNECT_TAG[0]}: {'yes' if has_connect_tag(knowledge_base.get('tags')) else 'NO'}")


# -- 1 and 2: knowledge bases -------------------------------------------------

def check_knowledge_bases(report, qconnect, assistant_id, query):
    report.section("Knowledge bases")

    associations = list(pages(
        qconnect, "list_assistant_associations", "assistantAssociationSummaries",
        assistantId=assistant_id,
    ))
    report.raw["knowledge_bases"] = []

    if not associations:
        report.line("The assistant has no knowledge base.")

    for association in associations:
        association_id = association["assistantAssociationId"]
        data = association.get("associationData", {})
        entry = {"association": association}
        report.raw["knowledge_bases"].append(entry)

        if "knowledgeBaseAssociation" not in data:
            report.line(f"association {association_id}: {short(data)}")
            continue

        knowledge_base_id = data["knowledgeBaseAssociation"]["knowledgeBaseId"]
        knowledge_base = report.attempt(
            "read the knowledge base", qconnect.get_knowledge_base, knowledgeBaseId=knowledge_base_id,
        )

        if knowledge_base is None:
            continue

        knowledge_base = knowledge_base["knowledgeBase"]
        entry["knowledge_base"] = knowledge_base

        report.line(f"{knowledge_base['name']}  ({knowledge_base_id})  status {knowledge_base['status']}")
        report.line(f"association {association_id}  tags {association.get('tags') or {}}")
        report.line(f"ingestion: {knowledge_base.get('ingestionStatus', 'not reported')}"
                    f"  last content change: {knowledge_base.get('lastContentModificationTime', 'never')}")
        report.line(f"tags: {knowledge_base.get('tags') or {}}")

        if knowledge_base["status"] != "ACTIVE":
            report.finding(f"Knowledge base '{knowledge_base['name']}' is {knowledge_base['status']}.")

        if knowledge_base.get("ingestionStatus") == "SYNC_FAILED":
            report.finding(
                f"Knowledge base '{knowledge_base['name']}' could not read its documents: "
                f"{knowledge_base.get('ingestionFailureReasons')}"
            )

        contents = report.attempt(
            "list the documents",
            lambda: list(pages(qconnect, "list_contents", "contentSummaries", knowledgeBaseId=knowledge_base_id)),
        )

        if contents is not None:
            entry["contents"] = contents
            by_status = {}

            for content in contents:
                by_status[content["status"]] = by_status.get(content["status"], 0) + 1

            report.line(f"documents: {len(contents)}  {by_status or ''}")

            if not contents:
                report.finding(f"Knowledge base '{knowledge_base['name']}' holds no documents.")
            elif set(by_status) != {"ACTIVE"}:
                report.finding(f"Knowledge base '{knowledge_base['name']}' has documents that are not ACTIVE: {by_status}.")

        search = report.attempt(
            "search the knowledge base",
            qconnect.retrieve,
            assistantId=assistant_id,
            retrievalConfiguration={"knowledgeSource": {"assistantAssociationIds": [association_id]}},
            retrievalQuery=query,
        )

        if search is not None:
            entry["search"] = {"query": query, "results": search.get("results", []), "errors": search.get("errors", [])}
            results = search.get("results", [])
            report.line(f"search \"{query}\" with your credentials: {len(results)} result(s)")

            for result in results[:2]:
                report.line(f"  - {short(result.get('contentText', ''), 160)}")

            for error in search.get("errors", []):
                report.finding(f"The search returned an error: {error.get('code')}: {error.get('message')}")

            if not results and not search.get("errors"):
                report.finding(f"The search of '{knowledge_base['name']}' found nothing, with your own credentials.")

    return [a["assistantAssociationId"] for a in associations]


# -- 3: agents ----------------------------------------------------------------

def retrieve_targets(tool):
    """The association IDs a Retrieve tool is bound to."""
    targets = []

    for override in tool.get("overrideInputValues", []):
        constant = override.get("value", {}).get("constant", {})

        if "assistantAssociationIds" not in override.get("jsonPath", ""):
            continue

        try:
            value = json.loads(constant.get("value", "[]"))
        except ValueError:
            value = constant.get("value")

        targets.extend(value if isinstance(value, list) else [value])

    return targets


def check_agents(report, connect, qconnect, instance_id, assistant_id, association_ids):
    report.section("AI agents")
    report.raw["agents"] = []

    summaries = list(pages(
        qconnect, "list_ai_agents", "aiAgentSummaries",
        assistantId=assistant_id, origin="CUSTOMER",
    ))

    for summary in summaries:
        if summary.get("type") != "ORCHESTRATION":
            continue

        agent = qconnect.get_ai_agent(assistantId=assistant_id, aiAgentId=summary["aiAgentId"])["aiAgent"]
        entry = {"agent": agent}
        report.raw["agents"].append(entry)

        configuration = agent.get("configuration", {}).get("orchestrationAIAgentConfiguration", {})
        tools = configuration.get("toolConfigurations", [])
        searches = False

        report.line(f"{agent['name']}  ({agent['aiAgentId']})  {agent.get('status', '')}")

        for tool in tools:
            report.line(f"  tool {tool.get('toolName')}  [{tool.get('toolType')}]  {tool.get('toolId', '')}")

            targets = retrieve_targets(tool)

            if targets or (tool.get("toolId") or "").endswith("Retrieve"):
                searches = True
                report.line(f"    searches association(s): {targets}")

                for target in targets:
                    if target not in association_ids:
                        report.finding(
                            f"Agent '{agent['name']}': its Retrieve tool points to association {target}, "
                            "which the assistant does not have."
                        )

                if not targets:
                    report.finding(f"Agent '{agent['name']}': its Retrieve tool is not bound to a knowledge base.")

        # Where Connect looks when the agent calls a tool.
        profiles = report.attempt(
            "list the agent's security profiles",
            lambda: list(pages(
                connect, "list_entity_security_profiles", "SecurityProfiles",
                InstanceId=instance_id, EntityType="AI_AGENT", EntityArn=unqualified(agent["aiAgentArn"]),
            )),
        )

        if profiles is None:
            continue

        entry["security_profiles"] = []
        permissions = set()

        for profile in profiles:
            described = report.attempt(
                "read a security profile", connect.describe_security_profile,
                InstanceId=instance_id, SecurityProfileId=profile["Id"],
            )
            granted = report.attempt(
                "read a security profile's permissions",
                lambda: list(pages(
                    connect, "list_security_profile_permissions", "Permissions",
                    InstanceId=instance_id, SecurityProfileId=profile["Id"],
                )),
            ) or []

            name = described["SecurityProfile"]["SecurityProfileName"] if described else profile["Id"]
            entry["security_profiles"].append({"id": profile["Id"], "name": name, "permissions": granted})
            permissions.update(granted)
            report.line(f"  security profile {name}: {sorted(granted)}")

        report.line(f"  (listed for {agent['aiAgentId']}, the agent's ARN without a qualifier: "
                    f"where Connect looks when the agent calls a tool)")

        report.attempt("check the agent's versions", check_agent_versions, report, connect, qconnect, instance_id, agent, entry)

        if not profiles:
            elsewhere = sorted(
                f"…{last_part(arn)[len(agent['aiAgentId']):]}" for arn, listed in entry.get("profiles_elsewhere", {}).items() if listed
            )
            report.finding(
                f"Agent '{agent['name']}' has no security profile on its ARN without a qualifier, where Connect looks "
                f"when the agent calls a tool: every tool call fails with \"{ENTITY_ERROR}\"."
                + (f" The profile it has on {', '.join(elsewhere)} is not found there." if elsewhere else "")
            )
        elif searches and RETRIEVE_PERMISSION not in permissions:
            report.finding(f"Agent '{agent['name']}' searches a knowledge base but lacks {RETRIEVE_PERMISSION}.")


def tool_summary(tool):
    return {
        "name": tool.get("toolName"),
        "type": tool.get("toolType"),
        "id": tool.get("toolId"),
        "overrides": tool.get("overrideInputValues") or [],
    }


def check_system_tools(report, qconnect, assistant_id):
    """The tools of the agents AWS ships with the assistant, to compare with
    the tools of the agents of this deployment. The ID of a built-in tool,
    such as the knowledge base search, is not in the documentation: it is
    read from an agent that has the tool, and it can change."""
    report.section("Tools of the agents AWS ships with the assistant")
    report.raw["system_agents"] = []

    for summary in pages(
        qconnect, "list_ai_agents", "aiAgentSummaries", assistantId=assistant_id, origin="SYSTEM",
    ):
        if summary.get("type") != "ORCHESTRATION":
            continue

        try:
            agent = qconnect.get_ai_agent(assistantId=assistant_id, aiAgentId=summary["aiAgentId"])["aiAgent"]
        except ClientError as error:
            # Seen in an account: an agent that is listed and yet "does not exist".
            report.line(f"{summary['name']}: cannot be read ({error.response['Error'].get('Message')})")
            continue

        configuration = agent.get("configuration", {}).get("orchestrationAIAgentConfiguration", {})
        tools = [tool_summary(tool) for tool in configuration.get("toolConfigurations", [])]

        report.raw["system_agents"].append({"name": agent["name"], "id": agent["aiAgentId"], "tools": tools, "agent": agent})
        report.line(f"{agent['name']}")

        for tool in tools:
            report.line(f"  tool {tool['name']}  [{tool['type']}]  {tool['id'] or ''}  {short(tool['overrides'], 200) if tool['overrides'] else ''}")

    if not report.raw["system_agents"]:
        report.line("none of type ORCHESTRATION")
        return

    theirs = {tool["id"] for agent in report.raw["system_agents"] for tool in agent["tools"] if tool["id"]}

    if not any(tool_id.startswith(BUILT_IN_TOOLS) for tool_id in theirs):
        return

    for entry in report.raw.get("agents", []):
        configuration = entry["agent"].get("configuration", {}).get("orchestrationAIAgentConfiguration", {})

        for tool in configuration.get("toolConfigurations", []):
            tool_id = tool.get("toolId") or ""

            if tool_id.startswith(BUILT_IN_TOOLS) and tool_id not in theirs:
                report.finding(
                    f"Agent '{entry['agent']['name']}' calls the built-in tool '{tool_id}', which none of the agents "
                    f"AWS ships uses. Theirs: {sorted(t for t in theirs if t.startswith(BUILT_IN_TOOLS))}."
                )


def profiles_of(connect, instance_id, entity_arn):
    """The security profile IDs Connect lists for an entity, or the reason it lists none."""
    try:
        return [profile["Id"] for profile in pages(
            connect, "list_entity_security_profiles", "SecurityProfiles",
            InstanceId=instance_id, EntityType="AI_AGENT", EntityArn=entity_arn,
        )], None
    except ClientError as error:
        return None, error.response["Error"].get("Message") or str(error)


def unqualified(agent_arn):
    """The ARN of an agent without "$LATEST" or a version number at its end.
    The service gives the ARN of an agent as "…/<agent ID>:$LATEST"."""
    path, _, last = agent_arn.rpartition("/")

    return f"{path}/{last.split(':')[0]}"


def check_agent_versions(report, connect, qconnect, instance_id, agent, entry):
    """Which published versions are there, and does Connect list a security
    profile under the ARN of a version or of the agent as last saved? One
    there is not found when the agent calls a tool.

    A call runs the agent as it was last saved; the version number in its
    trace is the number of the latest published version."""
    base = unqualified(agent["aiAgentArn"])
    entry["profiles_elsewhere"] = {}

    summaries = sorted(
        pages(
            qconnect, "list_ai_agent_versions", "aiAgentVersionSummaries",
            assistantId=agent["assistantId"], aiAgentId=agent["aiAgentId"],
        ),
        key=lambda version: version["versionNumber"],
    )

    entry["versions"] = []

    if not summaries:
        report.line("  no published version")

    for summary in summaries:
        number = summary["versionNumber"]
        latest = number == summaries[-1]["versionNumber"]
        version = {"number": number, "listed_arn": summary.get("aiAgentSummary", {}).get("aiAgentArn")}
        entry["versions"].append(version)

        # Does the version resolve, and what does the service call it?
        try:
            found = qconnect.get_ai_agent(assistantId=agent["assistantId"], aiAgentId=f"{agent['aiAgentId']}:{number}")
            version["arn"] = found["aiAgent"].get("aiAgentArn")
            version["modified"] = found["aiAgent"].get("modifiedTime")
        except ClientError as error:
            version["get_error"] = error.response["Error"].get("Message") or str(error)

        report.line(f"  version {number}{' (the number a trace shows)' if latest else ''}: "
                    f"{version.get('arn') or version.get('get_error')}")

        # The ARN a version goes by, as worked out here and as the service gives it.
        candidates = {f"{base}:{number}", version.get("arn"), version["listed_arn"]} - {None}
        version["security_profiles"] = {}

        for candidate in sorted(candidates):
            listed, problem = profiles_of(connect, instance_id, candidate)
            version["security_profiles"][candidate] = {"profiles": listed, "error": problem}
            entry["profiles_elsewhere"][candidate] = listed
            report.line(f"    security profiles of {candidate.rsplit('/', 1)[-1]}: "
                        f"{listed if problem is None else f'cannot be listed ({problem})'}")

    # The agent as last saved: the ARN the service and CloudFormation give for it.
    last_saved = f"{base}:$LATEST"
    listed, problem = profiles_of(connect, instance_id, last_saved)
    entry["last_saved_arn_profiles"] = {"profiles": listed, "error": problem}
    entry["profiles_elsewhere"][last_saved] = listed
    report.line(f"  security profiles of the agent as last saved ($LATEST): "
                f"{listed if problem is None else f'cannot be listed ({problem})'}")


def check_order_of_events(report, cloudtrail, agents, hours):
    """The calls that published a version or attached or removed a security
    profile, as CloudTrail recorded them (a few minutes late): what was asked
    of Connect, under which ARN, and what it answered."""
    report.section("Versions published and profiles attached (CloudTrail)")

    now = datetime.datetime.now(datetime.timezone.utc)
    events = []

    for name in (VERSION_PUBLISHED, *PROFILE_EVENTS):
        for event in pages(
            cloudtrail, "lookup_events", "Events",
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": name}],
            StartTime=now - datetime.timedelta(hours=hours), EndTime=now,
        ):
            detail = json.loads(event.get("CloudTrailEvent") or "{}")

            # What was asked and what came back; not who asked or from where.
            events.append({
                "time": event["EventTime"],
                "name": event["EventName"],
                "request": detail.get("requestParameters"),
                "response": detail.get("responseElements"),
                "error": detail.get("errorCode"),
                "error_message": detail.get("errorMessage"),
            })

    events.sort(key=lambda event: event["time"])
    report.raw["cloudtrail"] = events

    if not events:
        report.line(f"no such call in the last {hours} hours")

    for entry in agents:
        agent = entry["agent"]
        mine = [event for event in events if agent["aiAgentId"] in json.dumps(event["request"], default=str)]
        report.line(f"{agent['name']}")

        for event in mine:
            # Connect puts the reason of a refusal in the response.
            reason = event["error_message"] or (event["response"] or {}).get("Message") or ""
            outcome = f"  FAILED {event['error']}: {short(reason, 160)}" if event["error"] else ""
            report.line(f"  {event['time']}  {event['name']}  {short(event['request'], 220)}{outcome}")


# -- 4: the call, as the agent saw it -----------------------------------------

def find_contact(report, connect, instance_id, contact_id, hours):
    report.section("Call")

    if not contact_id:
        now = datetime.datetime.now(datetime.timezone.utc)
        found = connect.search_contacts(
            InstanceId=instance_id,
            TimeRange={
                "Type": "INITIATION_TIMESTAMP",
                "StartTime": now - datetime.timedelta(hours=hours),
                "EndTime": now,
            },
            Sort={"FieldName": "INITIATION_TIMESTAMP", "Order": "DESCENDING"},
            MaxResults=20,
        )["Contacts"]

        report.raw["recent_contacts"] = found

        for contact in found[:5]:
            report.line(f"{contact.get('InitiationTimestamp')}  {contact['Id']}  "
                        f"{contact.get('Channel')}  {contact.get('InitiationMethod')}")

        voice = [c for c in found if c.get("Channel") == "VOICE"]

        if not voice:
            report.finding(f"No call in the last {hours} hours. Use --hours or --contact-id.")
            return None

        contact_id = voice[0]["Id"]

    contact = connect.describe_contact(InstanceId=instance_id, ContactId=contact_id)["Contact"]
    report.raw["contact"] = contact

    report.line(f"looking at {contact_id}")
    report.line(f"started {contact.get('InitiationTimestamp')}  ended {contact.get('DisconnectTimestamp')}"
                f"  reason {contact.get('DisconnectReason')}")
    report.line(f"queue: {contact.get('QueueInfo') or 'never queued'}")
    report.line(f"answered by a person: {'yes' if contact.get('AgentInfo') else 'no'}")

    return contact


def print_message_values(report, label, messages):
    for message in messages or []:
        for value in message.get("values", []):
            report.line(f"      {label} {message.get('participant', '')}: {short(value, 500)}")


def check_trace(report, qconnect, assistant_id, contact):
    report.section("What the agent did (trace)")

    session_arn = (contact.get("WisdomInfo") or {}).get("SessionArn")

    if not session_arn:
        report.finding("The call has no AI agent session: the flow did not reach the agent.")
        return

    session_id = last_part(session_arn)
    report.line(f"session {session_id}")

    spans = report.attempt(
        "read the agent's trace",
        lambda: list(pages(qconnect, "list_spans", "spans", assistantId=assistant_id, sessionId=session_id)),
    )

    if spans is not None:
        report.raw["spans"] = spans
        spans.sort(key=lambda span: span.get("startTimestamp") or EARLIEST)

        if not spans:
            report.line("no trace yet (it can take a few minutes after the call)")

        # More than one agent: the conversation was handed over.
        agents = {span.get("attributes", {}).get("aiAgentName") for span in spans} - {None}

        for span in spans:
            attributes = span.get("attributes", {})
            report.line(
                f"{span.get('startTimestamp')}  {span.get('status', '?'):7}  {span.get('spanName')}"
                f"  {attributes.get('operationName', '')}"
                + (f"  [{attributes.get('aiAgentName', '?')}]" if len(agents) > 1 else "")
                + (f"  hands the conversation to {attributes['targetAgentId']}" if attributes.get("targetAgentId") else "")
            )

            if span.get("status") not in (None, "OK"):
                report.finding(
                    f"Step '{span.get('spanName')}' ended in {span.get('status')}: "
                    f"{span.get('statusDescription') or 'no description'}"
                    f" (error type: {attributes.get('errorType') or 'none'})"
                )
                print_message_values(report, "in ", attributes.get("inputMessages"))
                print_message_values(report, "out", attributes.get("outputMessages"))

                if ENTITY_ERROR in (span.get("statusDescription") or ""):
                    report.finding(
                        f"\"{ENTITY_ERROR}\": Connect found no security profile for agent "
                        f"'{attributes.get('aiAgentName', '?')}' when it called the tool. The profile has to be on the "
                        f"agent's ARN without a qualifier; see what Connect lists for the agent above."
                    )

                for error, missing in HANDOFF_ERRORS.items():
                    if error in (span.get("statusDescription") or ""):
                        report.finding(
                            f"\"{error}\", when '{attributes.get('aiAgentName', '?')}' called a tool: seen when {missing} "
                            f"See what Connect lists for each agent and each of its versions above."
                        )

            if attributes.get("returnReason"):
                report.line(f"      the agent ended with: {attributes['returnReason']}")

    messages = report.attempt(
        "read the conversation",
        lambda: list(pages(qconnect, "list_messages", "messages", assistantId=assistant_id, sessionId=session_id)),
    )

    if messages is not None:
        report.raw["messages"] = messages
        report.section("Conversation")

        for message in messages:
            value = message.get("value", {})

            if "text" in value:
                report.line(f"{message.get('participant')}: {short(value['text'].get('value', ''), 400)}")
            elif "toolUseResult" in value:
                result = value["toolUseResult"]
                report.line(f"TOOL {result.get('toolName')}: {short(result.get('toolResult'), 600)}")
            else:
                report.line(f"{message.get('participant')}: {short(value, 300)}")


def recorded_call(event):
    """What CloudTrail kept of a call: what was asked, by which service or
    role, and what came back. Not the session, the access key or the address."""
    detail = json.loads(event.get("CloudTrailEvent") or "{}")

    return {
        "time": event["EventTime"],
        "source": event.get("EventSource") or detail.get("eventSource"),
        "name": event["EventName"],
        "who": who_called(detail.get("userIdentity")),
        "request": detail.get("requestParameters"),
        "response": detail.get("responseElements"),
        "error": detail.get("errorCode"),
        "error_message": detail.get("errorMessage") or (detail.get("responseElements") or {}).get("Message"),
    }


def check_wiring_history(report, cloudtrail, days):
    """How assistants and knowledge bases were wired to an instance, in every
    deployment CloudTrail still has: the order of the calls, and the tags
    Connect added by itself right after them."""
    report.section(f"How assistants and knowledge bases were wired, last {days} days (CloudTrail)")

    now = datetime.datetime.now(datetime.timezone.utc)
    since = now - datetime.timedelta(days=days)
    calls = []

    for name in WIRING_EVENTS:
        for event in pages(
            cloudtrail, "lookup_events", "Events",
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": name}],
            StartTime=since, EndTime=now,
        ):
            call = recorded_call(event)

            # Integrations of other kinds (Lambda functions, applications) are not part of this.
            if name != "CreateIntegrationAssociation" or "WISDOM" in json.dumps(call["request"], default=str).upper():
                calls.append(call)

    # What was tagged in the minutes after each of those calls: Connect tags
    # the resources it is given access to.
    windows = []

    for call in sorted(calls, key=lambda call: call["time"]):
        start, end = call["time"] - datetime.timedelta(minutes=1), call["time"] + datetime.timedelta(minutes=4)

        if windows and start <= windows[-1][1]:
            windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
        else:
            windows.append((start, end))

    for start, end in windows:
        for event in pages(
            cloudtrail, "lookup_events", "Events",
            LookupAttributes=[{"AttributeKey": "EventName", "AttributeValue": "TagResource"}],
            StartTime=start, EndTime=end,
        ):
            call = recorded_call(event)

            if ":wisdom:" in json.dumps(call["request"], default=str):
                calls.append(call)

    calls.sort(key=lambda call: call["time"])
    report.raw["wiring_history"] = calls

    if not calls:
        report.line("nothing recorded")

    for call in calls:
        outcome = f"  FAILED {call['error']}: {short(call['error_message'] or '', 160)}" if call["error"] else ""
        created = short(call["response"], 200) if call["name"] != "TagResource" and call["response"] else ""
        report.line(f"{call['time']}  {call['name']}  by {call['who']}  {short(call['request'], 300)}  {created}{outcome}")


def who_called(identity):
    """The service or the role behind a recorded call. Not the session, the
    access key or the address."""
    identity = identity or {}
    issuer = (identity.get("sessionContext") or {}).get("sessionIssuer") or {}

    return identity.get("invokedBy") or issuer.get("userName") or identity.get("userName") or identity.get("type") or "?"


def check_trail_around_failures(report, cloudtrail, margin_seconds=45, most=400):
    """What AWS recorded while a step of the agent failed. The trace gives the
    agent's side of a failed tool call; if Connect made a call to another
    service for it and that call failed, it is here, with the role that made it."""
    failed = [span for span in report.raw.get("spans", []) if span.get("status") not in (None, "OK")]

    if not failed:
        return

    report.section("What AWS recorded around the failed step (CloudTrail)")

    margin = datetime.timedelta(seconds=margin_seconds)
    start = min(span["startTimestamp"] for span in failed) - margin
    end = max(span.get("endTimestamp") or span["startTimestamp"] for span in failed) + margin
    recorded = []

    for event in pages(cloudtrail, "lookup_events", "Events", StartTime=start, EndTime=end):
        recorded.append(recorded_call(event))

        if len(recorded) >= most:
            break

    recorded.sort(key=lambda event: event["time"])
    report.raw["cloudtrail_around_failure"] = recorded
    report.line(f"{len(recorded)} call(s) recorded between {start} and {end}")

    for event in recorded:
        outcome = f"  FAILED {event['error']}: {short(event['error_message'] or '', 200)}" if event["error"] else ""
        report.line(f"{event['time']}  {event['source']}  {event['name']}  by {event['who']}  "
                    f"{short(event['request'], 160)}{outcome}")

        if event["error"]:
            report.finding(
                f"While the agent's step failed, {event['source']} refused {event['name']} to {event['who']}: "
                f"{event['error']}: {short(event['error_message'] or '', 200)}"
            )


# -- 5: the call, as the contact flows saw it ---------------------------------

def check_flow_log(report, logs, instance_alias, contact):
    report.section("What the contact flows did (flow log)")

    started = contact.get("InitiationTimestamp") or datetime.datetime.now(datetime.timezone.utc)
    parameters = {
        "logGroupName": f"/aws/connect/{instance_alias}",
        "filterPattern": f'"{contact["Id"]}"',
        "startTime": int((started.timestamp() - 60) * 1000),
    }

    events = []

    for _ in range(20):
        page = logs.filter_log_events(**parameters)
        events.extend(page.get("events", []))

        if not page.get("nextToken"):
            break

        parameters["nextToken"] = page["nextToken"]

    entries = []

    for event in events:
        try:
            entries.append(json.loads(event["message"]))
        except ValueError:
            entries.append({"message": event["message"]})

    report.raw["flow_log"] = entries
    flows = []

    for entry in entries:
        flow = entry.get("ContactFlowName", "?")

        if flow not in flows:
            flows.append(flow)

        details = []
        parameters_logged = entry.get("Parameters") or {}

        for key in ("Text", "TextToSpeechType", "Voice", "Engine", "GlobalVoice", "GlobalEngine", "Queue", "FlowLoggingBehavior"):
            if isinstance(parameters_logged, dict) and parameters_logged.get(key):
                details.append(f"{key}={short(parameters_logged[key], 160)}")

        for key in ("Results", "ExternalResults", "ErrorDetails"):
            if entry.get(key):
                details.append(f"{key}={short(entry[key], 400)}")

        report.line(f"{entry.get('Timestamp', '')}  [{flow}]  {entry.get('ContactFlowModuleType', '')}"
                    f"  {'  '.join(details)}")

        # A block that failed, with what it was refused: the answer of a
        # voice provider, of the Lex bot, of a Lambda function.
        error = entry.get("ErrorDetails")

        if error or entry.get("Results") == "Error":
            error = error if isinstance(error, dict) else {"Message": error}
            said = ": ".join(str(part) for part in (error.get("ErrorCode"), error.get("Message")) if part)
            report.finding(
                f"Block '{entry.get('Identifier', '?')}' ({entry.get('ContactFlowModuleType', '?')}) of flow "
                f"'{flow}' failed: {said or 'the flow log gives no reason'}"
            )

    if not entries:
        report.line("no log entries for this call (they can take a minute to arrive)")

    report.line(f"flows that ran: {flows}")

    if DEFAULT_QUEUE_FLOW in flows:
        report.finding(
            f"While waiting for a person the caller was in '{DEFAULT_QUEUE_FLOW}', "
            "the flow every instance comes with. Its message is in English."
        )


def policy_document(document):
    """A policy document as a dict. boto3 decodes it; a raw answer is URL-encoded JSON."""
    return document if isinstance(document, dict) else json.loads(urllib.parse.unquote(document))


def role_policies(iam, role_name):
    """Every policy of a role, managed and inline: name -> document."""
    policies = {}

    for attached in pages(iam, "list_attached_role_policies", "AttachedPolicies", RoleName=role_name):
        policy = iam.get_policy(PolicyArn=attached["PolicyArn"])["Policy"]
        version = iam.get_policy_version(PolicyArn=attached["PolicyArn"], VersionId=policy["DefaultVersionId"])
        policies[attached["PolicyName"]] = policy_document(version["PolicyVersion"]["Document"])

    for name in pages(iam, "list_role_policies", "PolicyNames", RoleName=role_name):
        policies[name] = policy_document(iam.get_role_policy(RoleName=role_name, PolicyName=name)["PolicyDocument"])

    return policies


def print_role(report, iam, label, role_name):
    try:
        policies = role_policies(iam, role_name)
    except ClientError as error:
        report.line(f"{label} {role_name}: {error.response['Error'].get('Code')}")
        return None

    report.line(f"{label} {role_name}")

    for name, document in policies.items():
        statements = document.get("Statement", [])

        for statement in statements if isinstance(statements, list) else [statements]:
            report.line(f"  [{name}] {statement.get('Effect')} {short(statement.get('Action'), 200)} "
                        f"on {short(statement.get('Resource'), 200)}")

    return policies


def check_bot_roles(report, connect, lex, iam, instance):
    """The Lex bot sends the caller's turns to the agent with its role. Which
    role does the alias callers reach run as, and what may it do? For
    comparison: the role Connect itself keeps for the Lex bots it manages."""
    report.section("The role the Lex bot runs as")
    report.raw["bot_roles"] = {}

    for bot in pages(connect, "list_bots", "LexBots", InstanceId=instance["Id"], LexVersion="V2"):
        alias_arn = (bot.get("LexV2Bot") or {}).get("AliasArn")

        if not alias_arn:
            continue

        bot_id, alias_id = alias_arn.split("/")[-2:]
        alias = lex.describe_bot_alias(botId=bot_id, botAliasId=alias_id)
        version = lex.describe_bot_version(botId=bot_id, botVersion=alias["botVersion"])
        role_name = last_part(version["roleArn"])

        report.line(f"alias {alias.get('botAliasName')} -> version {alias['botVersion']} of {version.get('botName')}")
        report.attempt("read who transcribes the caller", check_speech_recognition, report, lex, bot_id, alias["botVersion"])
        report.raw["bot_roles"][role_name] = print_role(report, iam, "runs as", role_name)

    managed = f"AWSServiceRoleForLexV2Bots_AmazonConnect_{instance['Arn'].split(':')[4]}"

    if managed not in report.raw["bot_roles"]:
        report.raw["bot_roles"][managed] = print_role(report, iam, "Connect's own role for Lex bots:", managed)


def check_speech_recognition(report, lex, bot_id, bot_version):
    """Who transcribes the caller, in each language of the bot version that
    callers reach. A version keeps the speech recognition it was published
    with, so this is what a call gets, whatever was changed since."""
    report.raw.setdefault("speech_recognition", {})

    # The bot has a handful of locales: one page.
    for summary in lex.list_bot_locales(botId=bot_id, botVersion=bot_version).get("botLocaleSummaries", []):
        locale_id = summary["localeId"]
        locale = lex.describe_bot_locale(botId=bot_id, botVersion=bot_version, localeId=locale_id)
        settings = locale.get("speechRecognitionSettings") or {}
        model = ((settings.get("speechModelConfig") or {}).get("deepgramConfig") or {}).get("modelId")
        status = locale.get("botLocaleStatus")

        report.raw["speech_recognition"][locale_id] = {
            "preference": settings.get("speechModelPreference"), "model": model, "status": status,
        }
        report.line(
            f"  {locale_id}: the caller is transcribed by "
            f"{settings.get('speechModelPreference') or 'the model Lex uses by default (Standard)'}"
            f"{f' ({model})' if model else ''}; the language is {status}"
        )

        if status != "Built":
            report.finding(
                f"Language {locale_id} of the bot version callers reach ({bot_version}) is {status}, not Built"
                + (f": {'; '.join(locale['failureReasons'])}" if locale.get("failureReasons") else ".")
            )


def list_queue_flows_and_prompts(report, connect, instance_id):
    """What the instance has to build a waiting experience with."""
    report.section("Queue flows and prompts of the instance")

    flows = list(pages(
        connect, "list_contact_flows", "ContactFlowSummaryList",
        InstanceId=instance_id, ContactFlowTypes=["CUSTOMER_QUEUE"],
    ))
    prompts = list(pages(connect, "list_prompts", "PromptSummaryList", InstanceId=instance_id))

    report.raw["queue_flows"] = flows
    report.raw["prompts"] = prompts
    report.line(f"queue flows: {[flow['Name'] for flow in flows]}")
    report.line(f"prompts: {[prompt['Name'] for prompt in prompts]}")

    for flow in flows:
        if flow["Name"] == DEFAULT_QUEUE_FLOW:
            described = report.attempt(
                "read the default queue flow", connect.describe_contact_flow,
                InstanceId=instance_id, ContactFlowId=flow["Id"],
            )

            if described:
                report.raw["default_queue_flow"] = described["ContactFlow"]


# -- main ---------------------------------------------------------------------

def diagnose(arguments, session=None):
    session = session or boto3.Session(region_name=arguments.region)
    connect = session.client("connect")
    qconnect = session.client("qconnect")
    logs = session.client("logs")
    cloudtrail = session.client("cloudtrail")
    lex = session.client("lexv2-models")
    iam = session.client("iam")

    report = Report()

    instance = find_instance(report, connect, arguments.instance)
    instance_id = instance["Id"]

    assistant = report.attempt("read the assistant", find_assistant, report, connect, qconnect, instance_id)

    if assistant:
        assistant_id = assistant["assistantId"]
        association_ids = report.attempt(
            "check the knowledge bases", check_knowledge_bases, report, qconnect, assistant_id, arguments.query,
        ) or []
        report.attempt(
            "check the agents", check_agents, report, connect, qconnect, instance_id, assistant_id, association_ids,
        )
        report.attempt("read the tools of the system agents", check_system_tools, report, qconnect, assistant_id)
        report.attempt("list the integrations", check_integrations, report, connect, instance_id)
        report.attempt(
            "read CloudTrail", check_order_of_events, report, cloudtrail, report.raw.get("agents", []), arguments.trail_hours,
        )

    contact = report.attempt(
        "find the call", find_contact, report, connect, instance_id, arguments.contact_id, arguments.hours,
    )

    if contact:
        if assistant:
            report.attempt("read the trace", check_trace, report, qconnect, assistant["assistantId"], contact)
            report.attempt("read CloudTrail around the failure", check_trail_around_failures, report, cloudtrail)

        report.attempt("read the flow log", check_flow_log, report, logs, instance["InstanceAlias"], contact)

    report.attempt("read the bot's role", check_bot_roles, report, connect, lex, iam, instance)
    report.attempt("read the wiring history", check_wiring_history, report, cloudtrail, arguments.history_days)
    report.attempt("list queue flows and prompts", list_queue_flows_and_prompts, report, connect, instance_id)

    report.section("What looks wrong")

    for finding in report.findings:
        report.line(f"- {finding}")

    if not report.findings:
        report.line("Nothing found by these checks.")

    report.raw["findings"] = report.findings

    with open(arguments.output, "w", encoding="utf-8") as file:
        json.dump(report.raw, file, indent=2, default=str, ensure_ascii=False)

    print(f"\nEverything that was read is in {arguments.output}")

    return report


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="Why did the AI agent fail on a call? Reads only.")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")
    parser.add_argument("--contact-id", help="the call to look at (default: the last one)")
    parser.add_argument("--hours", type=int, default=6, help="how far back to look for the last call")
    parser.add_argument("--trail-hours", type=int, default=24,
                        help="how far back to look in CloudTrail for versions and profile attachments")
    parser.add_argument("--history-days", type=int, default=90,
                        help="how far back to look in CloudTrail for how knowledge bases were wired (it keeps 90 days)")
    parser.add_argument("--query", default=DEFAULT_QUERY, help="what to search the knowledge bases for")
    parser.add_argument("--output", default="diagnosis.json", help="file for everything that was read")

    return parser.parse_args(argv)


if __name__ == "__main__":
    diagnose(parse_arguments())
