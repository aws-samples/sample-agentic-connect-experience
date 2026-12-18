"""Unit tests of the Lambda handlers. AWS calls are replaced by stand-ins."""

import json

import pytest
from botocore.exceptions import ClientError

from conftest import load_handler
from test_diagnose_call import AGENT, AGENT_ID, INSTANCE_ID, PROFILE_ID, StandInClient

SESSION_ARN = "arn:aws:wisdom:us-east-1:111122223333:session/assistant-1/session-1"


class Recorder:
    """Stand-in for a boto3 client or resource: records calls, returns ``result``."""

    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result or {}
        self.error = error

    def __getattr__(self, operation):
        def call(**kwargs):
            self.calls.append((operation, kwargs))

            if self.error:
                raise self.error

            return self.result

        return call


def _contact_event(address=None, parameters=None):
    contact_data = {
        "ContactId": "contact-1",
        "InstanceARN": "arn:aws:connect:us-east-1:111122223333:instance/instance-1",
    }

    if address is not None:
        contact_data["CustomerEndpoint"] = {"Address": address, "Type": "TELEPHONE_NUMBER"}

    return {"Details": {"ContactData": contact_data, "Parameters": parameters or {}}}


# --- Country code extractor ---------------------------------------------------

# What the agentic voice flow passes: the experience's own codes and fallback.
FLOW_PARAMETERS = {"supported_country_codes": "+1,+34", "fallback_country_code": "+1"}


@pytest.fixture
def extractor(monkeypatch):
    monkeypatch.setenv("FALLBACK_COUNTRY_CODE", "+44")

    return load_handler("connect_pattern/assets/func_extract_country_code/index.py")


@pytest.mark.parametrize("address, expected", [
    ("+34612345678", "+34"),          # supported country
    ("+14155552671", "+1"),           # supported country
    ("+34 612 34 56 78", "+34"),      # formatted number
    ("+447911123456", "+1"),          # country without a language row
    ("+3461", "+1"),                  # too short to be a phone number
    ("34612345678", "+1"),            # not in E.164 format
    ("anonymous", "+1"),              # not a phone number
    ("sip:user@example.com", "+1"),
    ("", "+1"),
    (None, "+1"),                     # contact without a customer endpoint
])
def test_country_code_extractor(extractor, address, expected):
    assert extractor.handler(_contact_event(address, FLOW_PARAMETERS), None) == {"country_code": expected}


def test_country_code_extractor_serves_each_flow_with_its_own_codes(extractor):
    spanish_only = {"supported_country_codes": "+34", "fallback_country_code": "+34"}

    assert extractor.handler(_contact_event("+14155552671", spanish_only), None) == {"country_code": "+34"}
    assert extractor.handler(_contact_event("+14155552671", FLOW_PARAMETERS), None) == {"country_code": "+1"}


def test_country_code_extractor_prefers_the_longest_matching_code(extractor):
    parameters = {"supported_country_codes": "+1,+1242", "fallback_country_code": "+1"}

    assert extractor.handler(_contact_event("+12425551234", parameters), None) == {"country_code": "+1242"}
    assert extractor.handler(_contact_event("+14155552671", parameters), None) == {"country_code": "+1"}


def test_country_code_extractor_falls_back_to_its_default_without_parameters(extractor):
    assert extractor.handler(_contact_event("+34612345678"), None) == {"country_code": "+44"}


def test_country_code_extractor_accepts_a_null_customer_endpoint(extractor):
    # What Connect sends for a contact without a phone number, such as a chat.
    event = _contact_event(parameters=FLOW_PARAMETERS)
    event["Details"]["ContactData"]["CustomerEndpoint"] = None

    assert extractor.handler(event, None) == {"country_code": "+1"}


# --- Session data updater -----------------------------------------------------

@pytest.fixture
def updater(monkeypatch):
    module = load_handler("connect_pattern/assets/func_update_session_data/index.py")
    monkeypatch.setattr(module, "_connect", Recorder({"Contact": {"WisdomInfo": {"SessionArn": SESSION_ARN}}}))
    monkeypatch.setattr(module, "_qconnect", Recorder())

    return module


def test_session_data_updater_sets_every_parameter(updater):
    event = _contact_event(parameters={"language_name": "Spanish", "customer_address": "+34612345678"})

    assert updater.handler(event, None) == {"status": "success", "keysSet": "language_name,customer_address"}

    ((operation, call),) = updater._qconnect.calls
    assert operation == "update_session_data"
    assert (call["assistantId"], call["sessionId"], call["namespace"]) == ("assistant-1", "session-1", "Custom")
    assert call["data"] == [
        {"key": "language_name", "value": {"stringValue": "Spanish"}},
        {"key": "customer_address", "value": {"stringValue": "+34612345678"}},
    ]


def test_session_data_updater_does_nothing_without_parameters(updater):
    assert updater.handler(_contact_event(), None) == {"status": "success", "keysSet": ""}
    assert updater._qconnect.calls == []


def test_session_data_updater_reports_a_contact_without_session(updater, monkeypatch):
    monkeypatch.setattr(updater, "_connect", Recorder({"Contact": {}}))

    result = updater.handler(_contact_event(parameters={"language_name": "Spanish"}), None)

    assert result == {"status": "error", "errorCode": "RuntimeError"}
    assert updater._qconnect.calls == []


# --- Technician visit tool ----------------------------------------------------

@pytest.fixture
def technician_visit(monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "visits")
    module = load_handler("assets/technician_visit/tool/index.py")
    monkeypatch.setattr(module, "table", Recorder())

    return module


def _status(result):
    return json.loads(result["body"])["status"]


def test_technician_visit_records_the_windows_in_order(technician_visit):
    result = technician_visit.handler({
        "customer_address": "+34612345678",
        "accepted": True,
        "availability_windows": [
            {"start": "2026-06-19T14:00", "end": "2026-06-19T18:00"},
            {"start": "2026-06-18T09:00", "end": "2026-06-18T13:00"},
        ],
    }, None)

    assert _status(result) == "CONFIRMED"

    ((_, call),) = technician_visit.table.calls
    assert call["Key"] == {"CustomerAddress": "+34612345678"}
    assert call["ExpressionAttributeValues"][":decision"] == "CONFIRMED"
    assert [w["start"] for w in call["ExpressionAttributeValues"][":windows"]] == [
        "2026-06-18T09:00", "2026-06-19T14:00",
    ]


def test_technician_visit_records_a_decline(technician_visit):
    result = technician_visit.handler({"customer_address": "+34612345678", "accepted": False}, None)

    assert _status(result) == "REJECTED"

    ((_, call),) = technician_visit.table.calls
    assert call["ExpressionAttributeValues"] == {":decision": "REJECTED"}


def test_technician_visit_needs_windows_when_accepted(technician_visit):
    result = technician_visit.handler({"customer_address": "+34612345678", "accepted": True}, None)

    assert _status(result) == "SCHEDULE_ERROR"
    assert technician_visit.table.calls == []


# --- Outbound caller ----------------------------------------------------------

class FakeConnect:
    """Stand-in for the Connect client: two contact flows, and a record of the calls placed."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def get_paginator(self, operation):
        assert operation == "list_contact_flows"
        pages = [
            {"ContactFlowSummaryList": [{"Name": "Support", "Id": "flow-1"}]},
            {"ContactFlowSummaryList": [{"Name": "Orders", "Id": "flow-2"}]},
        ]

        class Paginator:
            def paginate(self, **_):
                return pages

        return Paginator()

    def start_outbound_voice_contact(self, **kwargs):
        if self.error:
            raise self.error

        self.calls.append(kwargs)


@pytest.fixture
def outbound_caller(monkeypatch):
    monkeypatch.setenv("INSTANCE_ID", "instance-1")
    monkeypatch.setenv("SOURCE_PHONE", "+34900000000")
    module = load_handler("connect_pattern/assets/func_start_outbound_call/index.py")
    monkeypatch.setattr(module, "connect", FakeConnect())

    return module


def test_outbound_call_runs_the_experience_named_in_the_request(outbound_caller):
    result = outbound_caller.handler({"customer_phone": "+34612345678", "experience": "Orders"}, None)

    assert result["statusCode"] == 200
    assert outbound_caller.connect.calls == [{
        "DestinationPhoneNumber": "+34612345678",
        "ContactFlowId": "flow-2",
        "InstanceId": "instance-1",
        "SourcePhoneNumber": "+34900000000",
        "TrafficType": "CAMPAIGN",
    }]


@pytest.mark.parametrize("event, status_code", [
    ({"experience": "Orders"}, 400),                                    # no phone number
    ({"customer_phone": "+34612345678"}, 400),                          # no experience
    ({"customer_phone": "+34612345678", "experience": "Billing"}, 404),  # unknown experience
])
def test_outbound_call_rejects_an_incomplete_or_unknown_request(outbound_caller, event, status_code):
    assert outbound_caller.handler(event, None)["statusCode"] == status_code
    assert outbound_caller.connect.calls == []


def test_outbound_call_reports_a_failure(outbound_caller, monkeypatch):
    monkeypatch.setattr(outbound_caller, "connect", FakeConnect(error=RuntimeError("Destination not allowed")))

    result = outbound_caller.handler({"customer_phone": "+34612345678", "experience": "Orders"}, None)

    assert result["statusCode"] == 500
    assert "Destination not allowed" in result["body"]


# --- Charger doctor tools -----------------------------------------------------

class FakeChargersTable:
    """In-memory stand-in for the DynamoDB table of chargers."""

    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get(Key["CustomerAddress"])

        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[Item["CustomerAddress"]] = dict(Item)

    def update_item(self, Key, ExpressionAttributeValues, **_):
        item = self.items[Key["CustomerAddress"]]
        item["state"] = ExpressionAttributeValues[":ready"]
        item.pop("error_code", None)


@pytest.fixture
def charger_tools(monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "chargers")
    get_status = load_handler("assets/charger_doctor/tools/get_status.py")
    reboot = load_handler("assets/charger_doctor/tools/reboot.py")

    import common

    table = FakeChargersTable()
    monkeypatch.setattr(common, "table", table)
    monkeypatch.setattr(reboot, "table", table)

    return get_status, reboot, table


def _result(response):
    return json.loads(response["body"])


def test_first_status_lookup_registers_a_demo_charger_with_a_fault(charger_tools):
    get_status, _, table = charger_tools

    status = _result(get_status.handler({"customer_address": "+34612345678"}, None))

    assert (status["status"], status["state"], status["error_code"]) == ("FOUND", "ERROR", "E008")
    assert status["charger_id"] == "EVC-5678"
    assert "+34612345678" in table.items


def test_reboot_needs_the_customers_confirmation(charger_tools):
    get_status, reboot, table = charger_tools
    get_status.handler({"customer_address": "+34612345678"}, None)

    for arguments in ({"customer_address": "+34612345678"},
                      {"customer_address": "+34612345678", "confirmed": False},
                      {"customer_address": "+34612345678", "confirmed": "true"}):
        assert _result(reboot.handler(arguments, None))["status"] == "NOT_CONFIRMED"

    assert table.items["+34612345678"]["state"] == "ERROR"


def test_reboot_clears_the_fault_and_status_confirms_it(charger_tools):
    get_status, reboot, _ = charger_tools
    get_status.handler({"customer_address": "+34612345678"}, None)

    rebooted = _result(reboot.handler({"customer_address": "+34612345678", "confirmed": True}, None))
    status = _result(get_status.handler({"customer_address": "+34612345678"}, None))

    # The restart tool says that it started, not how it ended: an answer that
    # already said READY made the agent tell the customer so without reading
    # the charger again (seen in a conversation with the deployed agent).
    assert rebooted == {"status": "REBOOTED", "state": "RESTARTING"}
    assert (status["state"], status["error_code"]) == ("READY", "NONE")


def test_reboot_of_an_unknown_charger_is_refused(charger_tools):
    _, reboot, _ = charger_tools

    result = _result(reboot.handler({"customer_address": "+34600000000", "confirmed": True}, None))

    assert result["status"] == "CHARGER_NOT_FOUND"


def test_status_lookup_reports_a_failure_instead_of_raising(charger_tools):
    get_status, _, _ = charger_tools

    assert _result(get_status.handler({}, None))["status"] == "LOOKUP_ERROR"


# --- Profile finder (custom resource) -------------------------------------------

class FakeProfiles:
    """Stand-in for the Connect client: the profiles and prompts a new instance has."""

    def __init__(self, appears_on_attempt=1, allowed_on_attempt=1):
        self.attempts = 0
        self.appears_on_attempt = appears_on_attempt
        self.allowed_on_attempt = allowed_on_attempt

    def get_paginator(self, operation):
        fake = self

        class Paginator:
            def paginate(self, InstanceId):
                fake.attempts += 1

                if fake.attempts < fake.allowed_on_attempt:
                    raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not yet"}}, operation)

                if fake.attempts < fake.appears_on_attempt:
                    return [{"SecurityProfileSummaryList": [], "RoutingProfileSummaryList": [], "PromptSummaryList": []}]

                return [
                    {"SecurityProfileSummaryList": [{"Name": "Agent", "Arn": "arn:agent"}],
                     "RoutingProfileSummaryList": [],
                     "PromptSummaryList": []},
                    {"SecurityProfileSummaryList": [{"Name": "Admin", "Arn": "arn:admin"}],
                     "RoutingProfileSummaryList": [{"Name": "Basic Routing Profile", "Arn": "arn:basic"}],
                     "PromptSummaryList": [{"Name": "Beep.wav", "Arn": "arn:beep"},
                                           {"Name": "CustomerQueue.wav", "Arn": "arn:queue-music"}]},
                ]

        return Paginator()


@pytest.fixture
def profile_finder(monkeypatch):
    module = load_handler("connect_pattern/assets/func_find_profile/index.py")
    monkeypatch.setattr(module, "connect", FakeProfiles())
    monkeypatch.setattr(module, "SECONDS_BETWEEN_ATTEMPTS", 0)

    return module


def _find(kind, name, request_type="Create"):
    return {
        "RequestType": request_type,
        "PhysicalResourceId": "arn:previous",
        "ResourceProperties": {"InstanceId": "instance-1", "Kind": kind, "Name": name},
    }


@pytest.mark.parametrize("kind, name, arn", [
    ("SecurityProfile", "Admin", "arn:admin"),
    ("RoutingProfile", "Basic Routing Profile", "arn:basic"),
    ("Prompt", "CustomerQueue.wav", "arn:queue-music"),
])
def test_profile_finder_returns_the_arn_of_the_profile_with_that_name(profile_finder, kind, name, arn):
    assert profile_finder.handler(_find(kind, name), None) == {"PhysicalResourceId": arn, "Data": {"Arn": arn}}


def test_profile_finder_tries_again_when_the_profile_is_not_listed_yet(profile_finder, monkeypatch):
    monkeypatch.setattr(profile_finder, "connect", FakeProfiles(appears_on_attempt=3))

    assert profile_finder.handler(_find("SecurityProfile", "Admin"), None)["Data"] == {"Arn": "arn:admin"}
    assert profile_finder.connect.attempts == 3


def test_profile_finder_waits_for_a_permission_granted_in_the_same_deployment(profile_finder, monkeypatch):
    monkeypatch.setattr(profile_finder, "connect", FakeProfiles(allowed_on_attempt=3))

    assert profile_finder.handler(_find("Prompt", "CustomerQueue.wav"), None)["Data"] == {"Arn": "arn:queue-music"}
    assert profile_finder.connect.attempts == 3


def test_profile_finder_gives_up_when_it_is_never_allowed_to_list(profile_finder, monkeypatch):
    monkeypatch.setattr(profile_finder, "connect", FakeProfiles(allowed_on_attempt=100))

    with pytest.raises(ClientError, match="AccessDeniedException"):
        profile_finder.handler(_find("Prompt", "CustomerQueue.wav"), None)

    assert profile_finder.connect.attempts == profile_finder.ATTEMPTS


def test_profile_finder_fails_the_deployment_when_there_is_no_such_profile(profile_finder):
    with pytest.raises(RuntimeError, match="no SecurityProfile called 'Supervisor'"):
        profile_finder.handler(_find("SecurityProfile", "Supervisor"), None)


def test_profile_finder_says_which_names_exist_when_the_one_asked_for_does_not(profile_finder):
    with pytest.raises(RuntimeError, match=r"no Prompt called 'Hold.wav'. It has: Beep.wav, CustomerQueue.wav\."):
        profile_finder.handler(_find("Prompt", "Hold.wav"), None)


def test_profile_finder_has_nothing_to_delete(profile_finder):
    assert profile_finder.handler(_find("SecurityProfile", "Admin", "Delete"), None) == {
        "PhysicalResourceId": "arn:previous",
    }


# --- Security profile of an AI agent, or of a published version of it -----------------------------

class AgentProfiles:
    """What Connect keeps: the security profiles under each ARN of an agent.
    It refuses what Connect refused in an account."""

    def __init__(self, attached=(), not_now=0, not_now_code="ResourceNotFoundException", refuse=None, cannot_list=False):
        self.attached = set(attached)       # (ARN, profile ID)
        self.not_now, self.not_now_code = not_now, not_now_code
        self.refuse = refuse
        self.cannot_list = cannot_list

    @staticmethod
    def _error(code, message, operation):
        return ClientError({"Error": {"Code": code, "Message": message}}, operation)

    def _associate(self, InstanceId, EntityType, EntityArn, SecurityProfiles):
        assert (InstanceId, EntityType) == (INSTANCE_ID, "AI_AGENT")

        # "…/<agent ID>:$LATEST:1" is not the ARN of anything.
        if EntityArn.rsplit("/", 1)[1].count(":") > 1:
            raise self._error("InvalidParameterException", "Invalid parameters for GetAiAgent", "AssociateSecurityProfiles")

        if self.refuse:
            raise self._error(self.refuse, "not allowed", "AssociateSecurityProfiles")

        if self.not_now:
            self.not_now -= 1
            raise self._error(self.not_now_code, "not now", "AssociateSecurityProfiles")

        self.attached |= {(EntityArn, profile["Id"]) for profile in SecurityProfiles}

        return {}

    def _disassociate(self, InstanceId, EntityType, EntityArn, SecurityProfiles):
        pairs = {(EntityArn, profile["Id"]) for profile in SecurityProfiles}

        if not pairs <= self.attached:
            raise self._error(
                "InvalidParameterException", "Can only disassociate security profile ids associated to the entity.",
                "DisassociateSecurityProfiles",
            )

        self.attached -= pairs

        return {}

    def _list(self, InstanceId, EntityType, EntityArn, **_):
        if self.cannot_list:
            raise self._error("AccessDeniedException", "not allowed", "ListEntitySecurityProfiles")

        return {"SecurityProfiles": [{"Id": profile} for arn, profile in sorted(self.attached) if arn == EntityArn]}

    def client(self):
        return StandInClient("connect", {
            "associate_security_profiles": self._associate,
            "disassociate_security_profiles": self._disassociate,
            "list_entity_security_profiles": self._list,
        })


def _binder(monkeypatch, **state):
    module = load_handler("connect_pattern/assets/func_bind_agent_profile/index.py")
    profiles = AgentProfiles(**state)
    monkeypatch.setattr(module, "connect", profiles.client())
    monkeypatch.setattr(module, "SECONDS_BETWEEN_ATTEMPTS", 0)

    return module, profiles


def _bind(agent_arn=f"{AGENT}:$LATEST", version=None, request_type="Create", physical_id=None):
    properties = {"ServiceToken": "arn:function", "InstanceId": INSTANCE_ID, "AgentArn": agent_arn, "SecurityProfileId": PROFILE_ID}

    if version is not None:
        properties["VersionNumber"] = version

    event = {"RequestType": request_type, "ResourceProperties": properties}

    if physical_id:
        event["PhysicalResourceId"] = physical_id

    return event


# As CloudFormation gives the ARN of an agent, without a qualifier, and as a version of it.
@pytest.mark.parametrize("agent_arn", [f"{AGENT}:$LATEST", AGENT, f"{AGENT}:7"])
# CloudFormation hands a number over as text, written either way.
@pytest.mark.parametrize("version", ["2", "2.0"])
def test_binder_attaches_the_profile_to_the_version_a_handoff_names(monkeypatch, agent_arn, version):
    """An agent that is handed a conversation gets its permissions from the
    profile on the ARN of that version: "…/<agent ID>:<number>" (seen in an
    account). The number goes where the qualifier is, not after it."""
    binder, profiles = _binder(monkeypatch)

    answer = binder.handler(_bind(agent_arn, version), None)

    assert profiles.attached == {(f"{AGENT}:2", PROFILE_ID)}
    assert answer == {
        "PhysicalResourceId": f"{AGENT}:2/{PROFILE_ID}",
        # How the hand-off names the agent, and what the profile is on.
        "Data": {"EntityArn": f"{AGENT}:2", "AgentVersion": f"{AGENT_ID}:2"},
    }


@pytest.mark.parametrize("agent_arn", [f"{AGENT}:$LATEST", AGENT])
def test_binder_attaches_the_profile_to_the_agent_without_a_version(monkeypatch, agent_arn):
    """The ARN without a qualifier is where Connect looks when the agent is
    called by a contact flow."""
    binder, profiles = _binder(monkeypatch)

    answer = binder.handler(_bind(agent_arn), None)

    assert profiles.attached == {(AGENT, PROFILE_ID)}
    assert answer == {"PhysicalResourceId": f"{AGENT}/{PROFILE_ID}", "Data": {"EntityArn": AGENT}}


def test_binder_leaves_a_profile_that_is_already_there(monkeypatch):
    binder, profiles = _binder(monkeypatch, attached={(f"{AGENT}:2", PROFILE_ID)})

    answer = binder.handler(_bind(version="2"), None)

    assert [method for method, _ in binder.connect.calls] == ["list_entity_security_profiles"]
    assert answer["PhysicalResourceId"] == f"{AGENT}:2/{PROFILE_ID}"


@pytest.mark.parametrize("code", [
    "ResourceNotFoundException",                # the version was published a moment ago
    "ResourceConflictException",                # the agent's profiles are being changed by another request
    "ConditionalOperationFailedException",
    "AccessDeniedException",                    # the function's permissions were granted a moment ago
])
def test_binder_tries_again_when_connect_says_not_now(monkeypatch, code):
    binder, profiles = _binder(monkeypatch, not_now=2, not_now_code=code)

    binder.handler(_bind(version="2"), None)

    assert profiles.attached == {(f"{AGENT}:2", PROFILE_ID)}
    assert [method for method, _ in binder.connect.calls].count("associate_security_profiles") == 3


def test_binder_fails_the_deployment_when_the_profile_cannot_be_attached(monkeypatch):
    binder, profiles = _binder(monkeypatch, refuse="InvalidParameterException")

    with pytest.raises(ClientError, match="InvalidParameterException"):
        binder.handler(_bind(version="2"), None)

    assert profiles.attached == set()
    # Not a case for trying again.
    assert [method for method, _ in binder.connect.calls].count("associate_security_profiles") == 1


def test_binder_attaches_the_profile_when_it_cannot_tell_whether_it_is_there(monkeypatch):
    binder, profiles = _binder(monkeypatch, cannot_list=True)

    binder.handler(_bind(version="2"), None)

    assert profiles.attached == {(f"{AGENT}:2", PROFILE_ID)}


def test_binder_moves_the_profile_to_a_new_version_in_two_steps(monkeypatch):
    """A new version is a new resource to CloudFormation: it is created, the
    agent that hands over is pointed to it, and only then is the one before
    deleted. Callers keep an agent that works throughout."""
    binder, profiles = _binder(monkeypatch)
    first = binder.handler(_bind(version="1"), None)["PhysicalResourceId"]

    second = binder.handler(_bind(version="2", request_type="Update", physical_id=first), None)["PhysicalResourceId"]

    assert second != first
    assert profiles.attached == {(f"{AGENT}:1", PROFILE_ID), (f"{AGENT}:2", PROFILE_ID)}

    # The properties of a delete are the ones of the resource that goes; the ID says what to remove.
    answer = binder.handler(_bind(version="1", request_type="Delete", physical_id=first), None)

    assert answer == {"PhysicalResourceId": first}
    assert profiles.attached == {(f"{AGENT}:2", PROFILE_ID)}


@pytest.mark.parametrize("physical_id", [
    f"{AGENT}:2/{PROFILE_ID}",                       # the version is gone, or the profile was never attached
    "FrontDoorStack-OrdersVersionProfile-1A2B3C",    # the ID CloudFormation makes up when the creation failed
])
def test_binder_never_fails_a_delete(monkeypatch, physical_id):
    """A failure here leaves a deployment that cannot roll back and a stack
    that cannot be deleted."""
    binder, profiles = _binder(monkeypatch)

    assert binder.handler(_bind(version="2", request_type="Delete", physical_id=physical_id), None) == {
        "PhysicalResourceId": physical_id,
    }
    assert profiles.attached == set()


def test_binder_gives_up_when_connect_keeps_saying_not_now(monkeypatch):
    binder, profiles = _binder(monkeypatch, not_now=100)

    with pytest.raises(ClientError, match="ResourceNotFoundException"):
        binder.handler(_bind(version="2"), None)

    assert [method for method, _ in binder.connect.calls].count("associate_security_profiles") == binder.ATTEMPTS
