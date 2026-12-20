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


def test_session_data_updater_marks_what_the_flow_had_no_value_for(updater):
    """A profile field of a caller who has no profile arrives empty. A session
    variable cannot be empty, and every variable a prompt names has to be
    set: the agent then reads "(none)", which its prompt explains."""
    import boto3
    from botocore.validate import ParamValidator

    from connect_pattern.prompts import NO_VALUE

    event = _contact_event(parameters={
        "language_name": "Spanish", "customer_name": "", "account_number": "  ", "plan": None,
        # In case a reference that cannot be resolved is passed as it is written.
        "city": "$.Customer.City",
    })

    assert updater.handler(event, None)["status"] == "success"

    ((_, call),) = updater._qconnect.calls
    values = {item["key"]: item["value"]["stringValue"] for item in call["data"]}

    assert values == {
        "language_name": "Spanish", "customer_name": "(none)", "account_number": "(none)", "plan": "(none)", "city": "(none)",
    }
    assert updater.NO_VALUE == NO_VALUE == "(none)"

    # A variable the flow names and passes nothing for at all is set too.
    updater._qconnect.calls.clear()
    named = _contact_event(parameters={"_variables": "language_name, customer_name,plan", "language_name": "Spanish", "extra": "x"})

    assert updater.handler(named, None) == {"status": "success", "keysSet": "language_name,customer_name,plan,extra"}
    assert {item["key"]: item["value"]["stringValue"] for item in updater._qconnect.calls[0][1]["data"]} == {
        "language_name": "Spanish", "customer_name": "(none)", "plan": "(none)", "extra": "x",
    }

    # The service takes this request, and would not take an empty value.
    shape = boto3.client("qconnect", region_name="us-east-1").meta.service_model.operation_model("UpdateSessionData").input_shape

    assert not ParamValidator().validate(call, shape).has_errors()

    call["data"][1]["value"]["stringValue"] = ""

    assert ParamValidator().validate(call, shape).has_errors()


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

ACCOUNT = "40123456"


class FakeChargersTable:
    """In-memory stand-in for the DynamoDB table of chargers: the chargers of
    an account, under the account number and the charger's identifier."""

    def __init__(self, chargers=()):
        self.items = {}

        for charger in chargers:
            self.put_item(Item=charger)

    def query(self, KeyConditionExpression, ExpressionAttributeValues):
        assert KeyConditionExpression == "AccountNumber = :account"

        return {"Items": [
            dict(item) for (account, _), item in sorted(self.items.items())
            if account == ExpressionAttributeValues[":account"]
        ]}

    def get_item(self, Key):
        assert set(Key) == {"AccountNumber", "ChargerId"}
        item = self.items.get((Key["AccountNumber"], Key["ChargerId"]))

        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[(Item["AccountNumber"], Item["ChargerId"])] = dict(Item)

    def update_item(self, Key, ExpressionAttributeValues, **_):
        item = self.items[(Key["AccountNumber"], Key["ChargerId"])]
        item["state"] = ExpressionAttributeValues[":ready"]
        item.pop("error_code", None)


def _chargers(account=ACCOUNT):
    """What an account has after signing up: two chargers, one stopped by an error."""
    common = {"AccountNumber": account, "model": "HomeCharge 11", "firmware_version": "3.2.1", "last_seen": "2026-12-19T10:00:00Z"}

    return [
        dict(common, ChargerId=f"EVC-{account[-4:]}-1", name="Garage", state="READY"),
        dict(common, ChargerId=f"EVC-{account[-4:]}-2", name="Driveway", state="ERROR", error_code="E008"),
    ]


@pytest.fixture
def charger_tools(monkeypatch):
    monkeypatch.setenv("TABLE_NAME", "chargers")
    get_status = load_handler("assets/charger_doctor/tools/get_status.py")
    reboot = load_handler("assets/charger_doctor/tools/reboot.py")

    import common

    table = FakeChargersTable(_chargers() + _chargers("49999999"))
    monkeypatch.setattr(common, "table", table)
    monkeypatch.setattr(reboot, "table", table)

    return get_status, reboot, table


def _result(response):
    return json.loads(response["body"])


def test_status_lists_the_chargers_of_the_callers_account_and_no_others(charger_tools):
    get_status, _, _ = charger_tools

    status = _result(get_status.handler({"account_number": ACCOUNT}, None))

    assert status["status"] == "FOUND"
    assert [(charger["charger_id"], charger["name"], charger["state"], charger["error_code"]) for charger in status["chargers"]] == [
        ("EVC-3456-1", "Garage", "READY", "NONE"), ("EVC-3456-2", "Driveway", "ERROR", "E008"),
    ]


@pytest.mark.parametrize("arguments", [{"account_number": "(none)"}, {"account_number": ""}, {}])
def test_status_says_so_when_the_callers_number_has_no_account(charger_tools, arguments):
    """The flow found no account for the number: the agent's variable reads "(none)"."""
    get_status, _, _ = charger_tools

    assert _result(get_status.handler(arguments, None))["status"] == "NO_ACCOUNT"


def test_status_says_so_when_the_account_has_no_charger(charger_tools):
    get_status, _, _ = charger_tools

    assert _result(get_status.handler({"account_number": "41111111"}, None))["status"] == "NO_CHARGERS"


def test_reboot_needs_the_customers_confirmation(charger_tools):
    _, reboot, table = charger_tools
    charger = {"account_number": ACCOUNT, "charger_id": "EVC-3456-2"}

    for arguments in (charger, dict(charger, confirmed=False), dict(charger, confirmed="true")):
        assert _result(reboot.handler(arguments, None))["status"] == "NOT_CONFIRMED"

    assert table.items[(ACCOUNT, "EVC-3456-2")]["state"] == "ERROR"


def test_reboot_clears_the_fault_and_status_confirms_it(charger_tools):
    get_status, reboot, table = charger_tools

    rebooted = _result(reboot.handler({"account_number": ACCOUNT, "charger_id": "EVC-3456-2", "confirmed": True}, None))
    status = _result(get_status.handler({"account_number": ACCOUNT}, None))

    # The restart tool says that it started, not how it ended: an answer that
    # already said READY made the agent tell the customer so without reading
    # the charger again (seen in a conversation with the deployed agent).
    assert rebooted == {"status": "REBOOTED", "state": "RESTARTING"}
    assert [(charger["state"], charger["error_code"]) for charger in status["chargers"]] == [("READY", "NONE"), ("READY", "NONE")]
    # The other account's charger with the same error is as it was.
    assert table.items[("49999999", "EVC-9999-2")]["state"] == "ERROR"


@pytest.mark.parametrize("arguments", [
    {"account_number": ACCOUNT, "charger_id": "EVC-0000-9"},        # no such charger
    {"account_number": ACCOUNT, "charger_id": "EVC-9999-2"},        # a charger of another account
    {"account_number": "(none)", "charger_id": "EVC-3456-2"},       # a caller without an account
    {"account_number": ACCOUNT},
])
def test_reboot_only_restarts_a_charger_of_the_callers_account(charger_tools, arguments):
    _, reboot, table = charger_tools
    before = {key: dict(item) for key, item in table.items.items()}

    assert _result(reboot.handler(dict(arguments, confirmed=True), None))["status"] == "CHARGER_NOT_FOUND"
    assert table.items == before


def test_charger_tools_report_a_failure_instead_of_raising(charger_tools, monkeypatch):
    get_status, reboot, table = charger_tools

    def broken(**_):
        raise RuntimeError("table is gone")

    monkeypatch.setattr(table, "query", broken)
    monkeypatch.setattr(table, "get_item", broken)

    assert _result(get_status.handler({"account_number": ACCOUNT}, None)) == {"status": "LOOKUP_ERROR", "reason": "table is gone"}
    assert _result(reboot.handler({"account_number": ACCOUNT, "charger_id": "EVC-3456-2", "confirmed": True}, None))["status"] == "REBOOT_ERROR"


# --- Sign-up tool -----------------------------------------------------------------

class FakeCustomerProfiles:
    """Stand-in for the Customer Profiles client. Calls and answers that do
    not fit the real API fail the test."""

    def __init__(self, profiles=()):
        import boto3

        self._model = boto3.client("customer-profiles", region_name="us-east-1").meta.service_model
        self.profiles = [dict(profile) for profile in profiles]
        self.calls = []

    def _check(self, operation, parameters):
        from botocore.validate import ParamValidator

        report = ParamValidator().validate(parameters, self._model.operation_model(operation).input_shape)

        assert not report.has_errors(), report.generate_report()
        assert parameters["DomainName"] == "amazon-connect-my-contact-center-domain"
        self.calls.append((operation, parameters))

    def search_profiles(self, **parameters):
        self._check("SearchProfiles", parameters)
        assert parameters["KeyName"] == "_phone"

        return {"Items": [dict(profile) for profile in self.profiles if profile.get("PhoneNumber") in parameters["Values"]]}

    def create_profile(self, **parameters):
        self._check("CreateProfile", parameters)
        profile = {key: value for key, value in parameters.items() if key != "DomainName"}
        self.profiles.append(dict(profile, ProfileId=f"profile-{len(self.profiles) + 1}"))

        return {"ProfileId": self.profiles[-1]["ProfileId"]}

    def update_profile(self, **parameters):
        self._check("UpdateProfile", parameters)
        (profile,) = [profile for profile in self.profiles if profile["ProfileId"] == parameters["ProfileId"]]
        profile.update({key: value for key, value in parameters.items() if key not in ("DomainName", "ProfileId")})

        return {"ProfileId": profile["ProfileId"]}


PHONE = "+34600000001"


def _sign_up(monkeypatch, profiles=(), chargers=()):
    monkeypatch.setenv("TABLE_NAME", "chargers")
    monkeypatch.setenv("DOMAIN_NAME", "amazon-connect-my-contact-center-domain")
    module = load_handler("assets/sign_up/tool/index.py")
    monkeypatch.setattr(module, "profiles", FakeCustomerProfiles(profiles))
    monkeypatch.setattr(module, "table", FakeChargersTable(chargers))

    return module


def test_sign_up_gives_a_new_caller_a_profile_an_account_and_two_chargers(monkeypatch):
    module = _sign_up(monkeypatch)
    drawn = []
    monkeypatch.setattr(module.secrets, "randbelow", lambda below: drawn.append(below) or 0)

    result = _result(module.handler({"customer_address": PHONE, "first_name": " Ana ", "last_name": "García"}, None))

    (profile,) = module.profiles.profiles
    account = profile["AccountNumber"]

    assert (profile["PhoneNumber"], profile["FirstName"], profile["LastName"]) == (PHONE, "Ana", "García")
    # Eight digits, the first never a zero: the lowest number that can be drawn.
    assert account == "10000000" and drawn == [90_000_000]

    assert result == {
        "status": "REGISTERED", "account_number": account, "first_name": "Ana",
        "chargers": [{"name": "Garage", "model": "HomeCharge 11"}, {"name": "Driveway", "model": "HomeCharge 22"}],
    }

    # The chargers are the account's, as the charger doctor's tools read them:
    # one is ready and one is stopped by the error the knowledge base explains.
    garage, driveway = (module.table.items[key] for key in sorted(module.table.items))

    assert {key[0] for key in module.table.items} == {account}
    assert (garage["ChargerId"], garage["state"], "error_code" in garage) == (f"EVC-{account[-4:]}-1", "READY", False)
    assert (driveway["ChargerId"], driveway["state"], driveway["error_code"]) == (f"EVC-{account[-4:]}-2", "ERROR", "E008")
    assert {"name", "model", "firmware_version", "last_seen"} <= set(garage)


def test_sign_up_fills_in_the_profile_connect_made_for_a_number_that_has_called(monkeypatch):
    """Connect makes a customer profile out of the record of a number's first
    call (seen in an account: the flow found one for a caller nobody had
    registered). A second profile for the same number would make the flow's
    look-up find several, and then none of their fields."""
    module = _sign_up(monkeypatch, profiles=[{"ProfileId": "made-by-connect", "PhoneNumber": PHONE}])

    result = _result(module.handler({"customer_address": PHONE, "first_name": "Ana"}, None))

    (profile,) = module.profiles.profiles

    assert result["status"] == "REGISTERED"
    assert (profile["ProfileId"], profile["FirstName"], profile["AccountNumber"]) == ("made-by-connect", "Ana", result["account_number"])
    assert "LastName" not in profile
    assert [operation for operation, _ in module.profiles.calls] == ["SearchProfiles", "UpdateProfile"]


def test_sign_up_leaves_a_customer_who_is_registered_as_they_are(monkeypatch):
    registered = {"ProfileId": "p-1", "PhoneNumber": PHONE, "FirstName": "Ana", "AccountNumber": ACCOUNT}
    module = _sign_up(monkeypatch, profiles=[registered], chargers=_chargers())
    before = dict(module.table.items)

    result = _result(module.handler({"customer_address": PHONE, "first_name": "Anna"}, None))

    assert (result["status"], result["account_number"], result["first_name"]) == ("ALREADY_REGISTERED", ACCOUNT, "Ana")
    assert [charger["name"] for charger in result["chargers"]] == ["Garage", "Driveway"]
    assert module.profiles.profiles == [registered] and module.table.items == before
    assert [operation for operation, _ in module.profiles.calls] == ["SearchProfiles"]


def test_sign_up_gives_chargers_to_an_account_that_lost_them(monkeypatch):
    registered = {"ProfileId": "p-1", "PhoneNumber": PHONE, "FirstName": "Ana", "AccountNumber": ACCOUNT}
    module = _sign_up(monkeypatch, profiles=[registered])

    result = _result(module.handler({"customer_address": PHONE, "first_name": "Ana"}, None))

    assert result["status"] == "ALREADY_REGISTERED" and len(result["chargers"]) == 2
    assert {key[0] for key in module.table.items} == {ACCOUNT}


@pytest.mark.parametrize("arguments, status", [
    ({"customer_address": PHONE}, "NAME_NEEDED"),
    ({"customer_address": PHONE, "first_name": "  "}, "NAME_NEEDED"),
    ({"first_name": "Ana"}, "NO_PHONE_NUMBER"),
    ({"customer_address": "(none)", "first_name": "Ana"}, "NO_PHONE_NUMBER"),
])
def test_sign_up_registers_nobody_without_a_name_and_a_number(monkeypatch, arguments, status):
    module = _sign_up(monkeypatch)

    assert _result(module.handler(arguments, None))["status"] == status
    assert module.profiles.calls == [] and module.table.items == {}


def test_sign_up_reports_a_failure_instead_of_raising(monkeypatch):
    module = _sign_up(monkeypatch)

    def refused(**_):
        raise RuntimeError("AccessDeniedException")

    monkeypatch.setattr(module.profiles, "search_profiles", refused)

    assert _result(module.handler({"customer_address": PHONE, "first_name": "Ana"}, None)) == {
        "status": "REGISTRATION_ERROR", "reason": "AccessDeniedException",
    }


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


# --- Remember the call ----------------------------------------------------------

PROFILE = "a" * 32
NUMBER = "+34600000001"
DOMAIN = "amazon-connect-my-contact-center-domain"
SUMMARY = "The customer ordered two pizzas for tonight."


@pytest.fixture
def memory(monkeypatch):
    monkeypatch.setenv("DOMAIN_NAME", DOMAIN)
    module = load_handler("connect_pattern/assets/func_remember_call/index.py")

    def with_profiles(found=(), error=None):
        def update(**_):
            if error:
                raise error

            return {"ProfileId": PROFILE}

        module.profiles = StandInClient("customer-profiles", {
            "search_profiles": {"Items": [{"ProfileId": profile_id, "PhoneNumber": NUMBER} for profile_id in found]},
            "update_profile": update,
        })

        return module

    module.with_profiles = with_profiles

    return with_profiles()


def _call_ended(**parameters):
    """What the flow passes when a call ends, as it passes it."""
    return _contact_event(NUMBER, {
        "summary": SUMMARY, "experience": "Orders", "ended_with": "Complete", "escalated_with": "Escalate",
        "profile_id": PROFILE, "customer_address": NUMBER, "attribute": "LastContact", **parameters,
    })


def test_a_call_is_written_on_the_profile_the_flow_found(memory):
    today = memory.datetime.datetime.now(memory.datetime.timezone.utc).date().isoformat()

    assert memory.handler(_call_ended(), None) == {"remembered": "true"}
    # One call to Customer Profiles: the flow already knows the profile.
    assert memory.profiles.calls == [("update_profile", {
        "DomainName": DOMAIN, "ProfileId": PROFILE,
        "Attributes": {"LastContact": f"{today} Orders: {SUMMARY}"},
    })]


def test_a_call_that_was_passed_to_a_person_says_so(memory):
    memory.handler(_call_ended(ended_with="Escalate", summary="The customer wants a refund."), None)

    ((_, update),) = memory.profiles.calls

    assert update["Attributes"]["LastContact"].endswith(" Orders, passed to a person: The customer wants a refund.")


def test_the_attribute_is_the_one_the_flow_names(memory):
    memory.handler(_call_ended(attribute="LastCall"), None)

    assert list(memory.profiles.calls[0][1]["Attributes"]) == ["LastCall"]

    memory.profiles.calls.clear()
    memory.handler(_call_ended(attribute=""), None)

    assert list(memory.profiles.calls[0][1]["Attributes"]) == ["LastContact"]


@pytest.mark.parametrize("profile_id", ["", "$.Customer.ProfileId", "not-a-profile-id"])
def test_without_a_profile_from_the_flow_the_caller_is_looked_up_by_number(memory, profile_id):
    """A reference the flow could not resolve arrives empty, or as it was written."""
    module = memory.with_profiles(found=[PROFILE])

    assert module.handler(_call_ended(profile_id=profile_id), None) == {"remembered": "true"}
    assert [operation for operation, _ in module.profiles.calls] == ["search_profiles", "update_profile"]
    assert module.profiles.calls[0][1] == {"DomainName": DOMAIN, "KeyName": "_phone", "Values": [NUMBER]}
    assert module.profiles.calls[1][1]["ProfileId"] == PROFILE


@pytest.mark.parametrize("found, address", [([], NUMBER), ([PROFILE, "b" * 32], NUMBER), ([PROFILE], ""), ([PROFILE], "$.CustomerEndpoint.Address")])
def test_a_caller_without_one_profile_is_not_remembered(memory, found, address):
    module = memory.with_profiles(found=found)

    answer = module.handler(_call_ended(profile_id="", customer_address=address), None)

    assert answer == {"remembered": "false", "why": "the caller has no customer profile, or more than one"}
    assert "update_profile" not in [operation for operation, _ in module.profiles.calls]


@pytest.mark.parametrize("summary", ["", "  ", None, "$.Lex.SessionAttributes.reason"])
def test_a_call_whose_agent_gave_no_reason_is_not_written_down(memory, summary):
    assert memory.handler(_call_ended(summary=summary), None) == {"remembered": "false", "why": "the agent gave no reason"}
    assert memory.profiles.calls == []


def test_an_entry_fits_a_profile_attribute(memory):
    """255 characters: Customer Profiles refuses more."""
    memory.handler(_call_ended(summary="The customer   ordered\n" + "pizza " * 80), None)

    kept = memory.profiles.calls[0][1]["Attributes"]["LastContact"]

    assert len(kept) == 255 and kept.endswith("…") and " Orders: The customer ordered pizza pizza" in kept

    short = memory.entry(memory.datetime.date(2026, 12, 19), "Orders", False, "Two pizzas.")

    assert short == "2026-12-19 Orders: Two pizzas."


def test_the_call_ends_the_same_when_it_cannot_be_written_down(memory):
    """The function answers, whatever happens: the flow goes on to hang up."""
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "UpdateProfile")
    module = memory.with_profiles(error=refused)

    answer = module.handler(_call_ended(), None)

    assert answer["remembered"] == "false" and "not allowed" in answer["why"]
    # Every value of the answer is text: the flow takes a map of strings.
    assert all(isinstance(value, str) for value in answer.values())
    assert module.handler({}, None) == {"remembered": "false", "why": "the agent gave no reason"}
