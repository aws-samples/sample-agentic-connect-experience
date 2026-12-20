"""Tests of ``scripts/forget_customer.py``.

No AWS call is made. As in ``test_diagnose_call.py``, the stand-in clients
check every call and every answer against the API model that ships with
boto3. Behind them is a small deployment that keeps its profiles and its
chargers, so a test can look at what is left after a run.
"""

import types

import pytest
from botocore.exceptions import ClientError

from conftest import load_handler
from test_diagnose_call import NOW, StandInSession, _connect_answers

NUMBER = "+34600000001"
DOMAIN = "amazon-connect-agentic-connect-experience-0a1b2c3d-domain"
TABLE = "AgenticConnectStack-ChargersTable270EEA4E-1ABCDEFGHIJKL"

# A customer: signing up put the account number and the name on the profile.
ANA = {"ProfileId": "a" * 32, "PhoneNumber": NUMBER, "FirstName": "Ana", "LastName": "García", "AccountNumber": "40123456"}
# What Connect keeps of a number that has called and never signed up.
CALLER = {"ProfileId": "b" * 32, "PhoneNumber": NUMBER}


def _charger(account, number, name):
    return {
        "AccountNumber": {"S": account}, "ChargerId": {"S": f"EVC-{account[-4:]}-{number}"},
        "name": {"S": name}, "state": {"S": "READY"},
    }


def _chargers(account):
    return [_charger(account, 1, "Garage"), _charger(account, 2, "Driveway")]


SOMEONE_ELSES = _charger("50999999", 1, "Garage")


def _refusal(operation):
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": f"{operation} is not allowed"}}, operation)


class Deployment:
    """Customer profiles and a chargers table that do what they are asked.

    ``lag`` is how many searches go on showing the profiles as they were
    before a change. ``refuse`` names the operations that fail.
    """

    def __init__(self, profiles=(), chargers=(), lag=0, refuse=(), resources=None):
        self.profiles = [dict(profile) for profile in profiles]
        self.chargers = [dict(charger) for charger in chargers]
        self.calls = []     # (operation, parameters), across the services, in order
        self.lag = lag
        self.refuse = set(refuse)
        self.resources = resources if resources is not None else [
            ("ChargersTable270EEA4E", "AWS::DynamoDB::Table", TABLE),
            ("SupportArticlesBucket1234ABCD", "AWS::S3::Bucket", "articles"),
        ]
        self._as_it_was = None

    def _answer(self, operation, answer):
        def call(**parameters):
            self.calls.append((operation, parameters))

            if operation in self.refuse:
                raise _refusal(operation)

            return answer(**parameters)

        return call

    def made(self, *operations):
        return [parameters for operation, parameters in self.calls if operation in operations]

    def order(self):
        return [operation for operation, _ in self.calls]

    # -- customer profiles ----------------------------------------------------

    def _search(self, Values, **_):
        profiles = self.profiles

        if self._as_it_was is not None and self.lag:
            self.lag -= 1
            profiles = self._as_it_was

        return {"Items": [dict(profile) for profile in profiles if profile.get("PhoneNumber") in Values]}

    def _update(self, ProfileId, DomainName, Attributes=None, **fields):
        self._as_it_was = [dict(profile) for profile in self.profiles]
        profile = next(profile for profile in self.profiles if profile["ProfileId"] == ProfileId)

        for field, value in fields.items():
            # "Specifying an empty string value means that any existing
            # value will be removed" (UpdateProfile, API reference).
            if value == "":
                profile.pop(field, None)
            else:
                profile[field] = value

        # The attributes that are named change, the others stay.
        attributes = {**(profile.get("Attributes") or {}), **(Attributes or {})}
        profile["Attributes"] = {name: value for name, value in attributes.items() if value != ""}

        if not profile["Attributes"]:
            del profile["Attributes"]

        return {"ProfileId": ProfileId}

    def _delete(self, ProfileId, DomainName):
        self._as_it_was = [dict(profile) for profile in self.profiles]
        self.profiles = [profile for profile in self.profiles if profile["ProfileId"] != ProfileId]

        return {"Message": "OK"}

    # -- the chargers table ---------------------------------------------------

    def _query(self, ExpressionAttributeValues, **_):
        account = ExpressionAttributeValues[":account"]
        found = [charger for charger in self.chargers if charger["AccountNumber"] == account]

        return {"Items": found, "Count": len(found)}

    def _delete_item(self, Key, **_):
        self.chargers = [
            charger for charger in self.chargers
            if (charger["AccountNumber"], charger["ChargerId"]) != (Key["AccountNumber"], Key["ChargerId"])
        ]

        return {}

    def _resources(self, **_):
        return {"StackResourceSummaries": [
            {"LogicalResourceId": logical_id, "PhysicalResourceId": physical_id, "ResourceType": resource_type,
             "LastUpdatedTimestamp": NOW, "ResourceStatus": "CREATE_COMPLETE"}
            for logical_id, resource_type, physical_id in self.resources
        ]}

    def session(self, *services):
        """A session with the services a run is expected to need: asking for
        another one fails the test."""
        answers = {
            "connect": _connect_answers(),
            "customer-profiles": {
                "search_profiles": self._answer("search_profiles", self._search),
                "update_profile": self._answer("update_profile", self._update),
                "delete_profile": self._answer("delete_profile", self._delete),
            },
            "dynamodb": {
                "query": self._answer("query", self._query),
                "delete_item": self._answer("delete_item", self._delete_item),
            },
            "cloudformation": {
                "list_stack_resources": self._answer("list_stack_resources", self._resources),
            },
        }

        return StandInSession(**{service: answers[service] for service in ("connect", "customer-profiles", *services)})


EVERYTHING = ("dynamodb", "cloudformation")


@pytest.fixture
def script(monkeypatch):
    module = load_handler("scripts/forget_customer.py")
    module.slept = []
    monkeypatch.setattr(module.time, "sleep", module.slept.append)

    return module


def _forget(script, deployment, *arguments, services=EVERYTHING):
    return script.forget(script.parse_arguments([NUMBER, *arguments]), session=deployment.session(*services))


def test_a_customer_is_forgotten(script, capsys):
    """The account's chargers, and then what signing up wrote on the profile.
    The profile stays, as the one Connect keeps of any caller."""
    deployment = Deployment([ANA], [*_chargers("40123456"), SOMEONE_ELSES])

    result = _forget(script, deployment)

    assert deployment.profiles == [{"ProfileId": ANA["ProfileId"], "PhoneNumber": NUMBER}]
    assert deployment.chargers == [SOMEONE_ELSES]
    assert result["left"] == [] and result["profiles"] == [ANA] and result["chargers"] == _chargers("40123456")

    # Looked up by the number, in the domain the pattern gives an instance.
    assert deployment.made("search_profiles")[0] == {"DomainName": DOMAIN, "KeyName": "_phone", "Values": [NUMBER]}
    # The table is the one of the sample's shared stack.
    assert deployment.made("list_stack_resources") == [{"StackName": "AgenticConnectStack"}]
    assert deployment.made("query") == [{
        "TableName": TABLE, "KeyConditionExpression": "AccountNumber = :account",
        "ExpressionAttributeValues": {":account": {"S": "40123456"}},
    }]
    assert deployment.made("delete_item") == [
        {"TableName": TABLE, "Key": {"AccountNumber": {"S": "40123456"}, "ChargerId": {"S": f"EVC-3456-{number}"}}}
        for number in (1, 2)
    ]
    assert deployment.made("update_profile") == [{
        "DomainName": DOMAIN, "ProfileId": ANA["ProfileId"], "AccountNumber": "", "FirstName": "", "LastName": "",
    }]
    assert deployment.made("delete_profile") == []

    said = capsys.readouterr().out

    assert f"{ANA['ProfileId']}: Ana García, account 40123456" in said
    assert f"chargers in {TABLE}: EVC-3456-1 (Garage), EVC-3456-2 (Driveway) → removed" in said
    assert f"{NUMBER} has no account now" in said and "!!" not in said


def test_what_is_remembered_of_the_customers_last_call_goes_too(script, capsys):
    """A customer who is forgotten has not called: the agents of their next
    call must not be told of a call of the customer they were."""
    last = "2026-12-18 ChargerDoctor: The Driveway charger was restarted."
    remembered = dict(ANA, Attributes={"LastContact": last, "Plan": "home"})
    deployment = Deployment([remembered], _chargers("40123456"))

    _forget(script, deployment)

    # What else the profile has stays.
    assert deployment.profiles == [{"ProfileId": ANA["ProfileId"], "PhoneNumber": NUMBER, "Attributes": {"Plan": "home"}}]
    assert deployment.made("update_profile") == [{
        "DomainName": DOMAIN, "ProfileId": ANA["ProfileId"], "AccountNumber": "", "FirstName": "", "LastName": "",
        "Attributes": {"LastContact": ""},
    }]

    said = capsys.readouterr().out

    assert f"account 40123456; last call: {last}" in said and "→ account number, name and last call removed from the profile" in said


def test_a_customer_without_a_last_call_is_forgotten_as_before(script, capsys):
    deployment = Deployment([dict(ANA, Attributes={"Plan": "home"})])

    _forget(script, deployment)

    assert "Attributes" not in deployment.made("update_profile")[0]
    assert "→ account number and name removed from the profile" in capsys.readouterr().out


def test_the_chargers_go_before_the_account_number(script):
    """Without the account number on the profile, nothing leads to the
    chargers a run left behind."""
    deployment = Deployment([ANA], _chargers("40123456"))

    _forget(script, deployment)

    assert deployment.order() == [
        "search_profiles", "list_stack_resources", "query", "delete_item", "delete_item", "update_profile", "search_profiles",
    ]


@pytest.mark.parametrize("refused, chargers_left, account_left", [
    ("delete_item", 2, True),
    ("update_profile", 0, True),
])
def test_a_run_that_stops_halfway_is_finished_by_the_next_one(script, refused, chargers_left, account_left):
    deployment = Deployment([ANA], _chargers("40123456"), refuse=[refused])

    with pytest.raises(ClientError):
        _forget(script, deployment)

    assert len(deployment.chargers) == chargers_left
    assert ("AccountNumber" in deployment.profiles[0]) is account_left

    deployment.refuse.clear()
    result = _forget(script, deployment)

    assert deployment.chargers == [] and deployment.profiles == [{"ProfileId": ANA["ProfileId"], "PhoneNumber": NUMBER}]
    assert result["left"] == []


def test_a_caller_who_has_not_signed_up_is_left_alone(script, capsys):
    """The chargers table is not even looked for: the script can look at a
    number where there is no such table."""
    deployment = Deployment([CALLER], [SOMEONE_ELSES])

    result = _forget(script, deployment, services=())

    assert deployment.order() == ["search_profiles"]
    assert deployment.profiles == [CALLER] and deployment.chargers == [SOMEONE_ELSES]
    assert result == {"profiles": [CALLER], "chargers": [], "left": []}

    said = capsys.readouterr().out

    assert f"{CALLER['ProfileId']}: no name, no account" in said and "nothing to forget" in said
    assert "== Check" not in said


def test_a_number_the_deployment_has_never_heard_from(script, capsys):
    deployment = Deployment([dict(ANA, PhoneNumber="+34600000002")], _chargers("40123456"))

    result = _forget(script, deployment, services=())

    assert deployment.order() == ["search_profiles"]
    assert result == {"profiles": [], "chargers": [], "left": []}
    assert "has never heard from this number" in capsys.readouterr().out

    # Said once, with --dry-run as without it.
    _forget(script, deployment, "--dry-run", services=())

    assert "Nothing" not in capsys.readouterr().out.replace("Nothing to do.", "")


@pytest.mark.parametrize("more", [(), ("--delete-profile",)])
def test_a_dry_run_shows_what_the_number_has_and_changes_nothing(script, capsys, more):
    deployment = Deployment([ANA, CALLER], [*_chargers("40123456"), SOMEONE_ELSES])

    result = _forget(script, deployment, "--dry-run", *more)

    assert deployment.profiles == [ANA, CALLER] and len(deployment.chargers) == 3
    assert deployment.order() == ["search_profiles", "list_stack_resources", "query"]
    assert result == {"profiles": [ANA, CALLER], "chargers": _chargers("40123456"), "left": []}

    said = capsys.readouterr().out

    assert "account 40123456" in said and "no name, no account" in said
    assert f"chargers in {TABLE}: EVC-3456-1 (Garage), EVC-3456-2 (Driveway)\n" in said
    assert "Nothing was changed (--dry-run)." in said
    assert "removed" not in said and "deleted" not in said and "== Check" not in said


def test_the_profile_can_be_deleted_too(script, capsys):
    """The number is then one that has never called."""
    deployment = Deployment([ANA], [*_chargers("40123456"), SOMEONE_ELSES])

    result = _forget(script, deployment, "--delete-profile")

    assert deployment.profiles == [] and deployment.chargers == [SOMEONE_ELSES]
    assert deployment.order() == [
        "search_profiles", "list_stack_resources", "query", "delete_item", "delete_item", "delete_profile", "search_profiles",
    ]
    assert deployment.made("delete_profile") == [{"DomainName": DOMAIN, "ProfileId": ANA["ProfileId"]}]
    assert result["left"] == []

    said = capsys.readouterr().out

    assert "→ profile deleted" in said and f"No profile has {NUMBER} now" in said


def test_the_profile_of_a_caller_without_an_account_can_be_deleted(script):
    deployment = Deployment([CALLER])

    result = _forget(script, deployment, "--delete-profile", services=())

    assert deployment.profiles == [] and result["left"] == []
    assert deployment.order() == ["search_profiles", "delete_profile", "search_profiles"]


def test_every_profile_of_the_number_is_forgotten(script):
    """A number can have more than one profile, and more than one account."""
    twin = dict(ANA, ProfileId="c" * 32, AccountNumber="40777777")
    deployment = Deployment([ANA, CALLER, twin], [*_chargers("40123456"), *_chargers("40777777"), SOMEONE_ELSES])

    result = _forget(script, deployment)

    assert deployment.profiles == [
        {"ProfileId": ANA["ProfileId"], "PhoneNumber": NUMBER}, CALLER, {"ProfileId": twin["ProfileId"], "PhoneNumber": NUMBER},
    ]
    assert deployment.chargers == [SOMEONE_ELSES]
    assert [update["ProfileId"] for update in deployment.made("update_profile")] == [ANA["ProfileId"], twin["ProfileId"]]
    # The table is found once.
    assert len(deployment.made("list_stack_resources")) == 1
    assert result["left"] == []


def test_the_table_and_the_stack_can_be_named(script):
    deployment = Deployment([ANA], _chargers("40123456"))

    _forget(script, deployment, "--table", "my-chargers", services=("dynamodb",))

    assert {call["TableName"] for call in deployment.made("query", "delete_item")} == {"my-chargers"}

    deployment = Deployment([ANA], _chargers("40123456"))

    _forget(script, deployment, "--stack", "MyShared")

    assert deployment.made("list_stack_resources") == [{"StackName": "MyShared"}]


@pytest.mark.parametrize("resources, said", [
    ([], "has 0 tables"),
    # Not the chargers table, and not a table.
    ([("OtherTable12345678", "AWS::DynamoDB::Table", "other"), ("ChargersTableAlarm1234ABCD", "AWS::CloudWatch::Alarm", "alarm")], "has 0 tables"),
    ([("ChargersTable270EEA4E", "AWS::DynamoDB::Table", TABLE), ("ChargersTableV21234ABCD", "AWS::DynamoDB::Table", "second")], "has 2 tables"),
])
def test_a_stack_without_one_chargers_table_stops_the_run_before_anything_changes(script, resources, said):
    deployment = Deployment([ANA], _chargers("40123456"), resources=resources)

    with pytest.raises(SystemExit) as stopped:
        _forget(script, deployment)

    assert said in str(stopped.value) and "--table" in str(stopped.value)
    assert deployment.profiles == [ANA] and len(deployment.chargers) == 2
    assert deployment.order() == ["search_profiles", "list_stack_resources"]


def test_a_stack_that_cannot_be_read_stops_the_run_before_anything_changes(script):
    deployment = Deployment([ANA], _chargers("40123456"), refuse=["list_stack_resources"])

    with pytest.raises(SystemExit) as stopped:
        _forget(script, deployment)

    assert "list_stack_resources is not allowed" in str(stopped.value)
    assert "--stack" in str(stopped.value) and "--table" in str(stopped.value)
    assert deployment.profiles == [ANA] and len(deployment.chargers) == 2


@pytest.mark.parametrize("number", ["34600000001", "+34 600 000 001", "+0034600000001", "+123456", "+1234567890123456", "ana", ""])
def test_only_a_phone_number_is_taken(script, number):
    """Before anything is asked of AWS: a session is not even opened."""
    with pytest.raises(SystemExit) as stopped:
        script.forget(script.parse_arguments([number]), session=StandInSession())

    assert "+34600000000" in str(stopped.value)


def test_another_instance_can_be_named(script):
    deployment = Deployment([CALLER])

    _forget(script, deployment, "--instance", "something", services=())

    assert deployment.made("search_profiles")[0]["DomainName"] == "amazon-connect-something-else-domain"


def test_the_check_waits_for_the_search_to_show_the_change(script, capsys):
    deployment = Deployment([ANA], lag=2)

    result = _forget(script, deployment)

    assert result["left"] == []
    assert deployment.order().count("search_profiles") == 1 + 3
    assert script.slept == [script.SECONDS_BETWEEN_ATTEMPTS] * 2
    assert "has no account now" in capsys.readouterr().out


@pytest.mark.parametrize("more, still", [((), "account 40123456"), (("--delete-profile",), "account 40123456")])
def test_a_change_that_does_not_show_is_said(script, capsys, more, still):
    deployment = Deployment([ANA], lag=99)

    result = _forget(script, deployment, *more)

    assert result["left"] == [ANA]
    assert deployment.order().count("search_profiles") == 1 + script.CHECK_ATTEMPTS
    assert script.slept == [script.SECONDS_BETWEEN_ATTEMPTS] * (script.CHECK_ATTEMPTS - 1)

    said = capsys.readouterr().out

    assert f"!! {NUMBER} still shows {ANA['ProfileId']}: Ana García, {still}" in said
    assert "has no account now" not in said and "No profile has" not in said


def test_a_profile_that_is_left_after_a_delete_is_not_taken_for_gone(script):
    """After --delete-profile the check wants no profile at all, with or
    without an account."""
    deployment = Deployment([CALLER], lag=99)

    result = _forget(script, deployment, "--delete-profile", services=())

    assert result["left"] == [CALLER]


def _main(script, monkeypatch, deployment, *arguments, services=EVERYTHING):
    session = deployment.session(*services)
    asked = []

    def open_session(region_name):
        asked.append(region_name)

        return session

    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=open_session))

    return script.main([NUMBER, *arguments]), asked


def test_the_script_ends_well_when_the_number_has_no_account(script, monkeypatch):
    for deployment, arguments in (
            (Deployment([ANA], _chargers("40123456")), ()),
            (Deployment([ANA], _chargers("40123456")), ("--dry-run",)),
            (Deployment([CALLER]), ()),
            (Deployment(), ()),
    ):
        assert _main(script, monkeypatch, deployment, *arguments) == (0, ["us-east-1"])

    assert _main(script, monkeypatch, Deployment(), "--region", "eu-west-2") == (0, ["eu-west-2"])


def test_the_script_fails_when_the_change_does_not_show(script, monkeypatch):
    assert _main(script, monkeypatch, Deployment([ANA], lag=99))[0] == 1


def test_the_script_says_what_stopped_it(script, monkeypatch):
    deployment = Deployment([ANA], _chargers("40123456"), refuse=["update_profile"])

    with pytest.raises(SystemExit) as stopped:
        _main(script, monkeypatch, deployment)

    assert "Stopped: " in str(stopped.value) and "update_profile is not allowed" in str(stopped.value)
    assert "running the script again" in str(stopped.value)
