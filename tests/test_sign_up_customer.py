"""Tests of ``scripts/sign_up_customer.py``.

No AWS call is made. As in ``test_diagnose_call.py``, the stand-in clients
check every call and every answer against the API model that ships with boto3.
"""

import io
import json
import types

import pytest
from botocore.exceptions import ClientError

from conftest import load_handler
from test_diagnose_call import NOW, StandInSession, _connect_answers

NUMBER = "+34600000001"
DOMAIN = "amazon-connect-agentic-connect-experience-0a1b2c3d-domain"
FUNCTION = "SignUpStack-FuncRegisterCustomer1A2B3C4D-AbCdEfGhIjKl"
ANSWER = {"status": "REGISTERED", "account_number": "40123456", "first_name": "Ana",
          "chargers": [{"name": "Garage", "model": "HomeCharge 11"}, {"name": "Driveway", "model": "HomeCharge 22"}]}
ANA = {"ProfileId": "a" * 32, "PhoneNumber": NUMBER, "FirstName": "Ana", "LastName": "García", "AccountNumber": "40123456"}


def _session(answer=ANSWER, searches=([ANA],), resources=None, function_error=None, calls=None):
    """``searches`` are the answers of the look-ups by the number, in order;
    the last one is given again when there are more look-ups."""
    calls = [] if calls is None else calls
    searches = list(searches)

    def invoke(**parameters):
        calls.append(("invoke", parameters))
        body = {"statusCode": 200, "body": json.dumps(answer)} if not function_error else {"errorMessage": "boom"}

        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(body).encode()), **({"FunctionError": function_error} if function_error else {})}

    def search(**parameters):
        calls.append(("search_profiles", parameters))

        return {"Items": searches.pop(0) if len(searches) > 1 else searches[0]}

    def stack_resources(**parameters):
        calls.append(("list_stack_resources", parameters))

        if isinstance(resources, Exception):
            raise resources

        return {"StackResourceSummaries": [
            {"LogicalResourceId": logical_id, "PhysicalResourceId": physical_id, "ResourceType": resource_type,
             "LastUpdatedTimestamp": NOW, "ResourceStatus": "CREATE_COMPLETE"}
            for logical_id, resource_type, physical_id in (resources if resources is not None else [
                ("FuncRegisterCustomer1A2B3C4D", "AWS::Lambda::Function", FUNCTION),
                ("FuncRegisterCustomerServiceRole5E6F7A8B", "AWS::IAM::Role", "a-role"),
                ("SignUpDataTableUpdater9C0D1E2F", "AWS::Lambda::Function", "another-function"),
            ])
        ]}

    session = StandInSession(**{
        "connect": _connect_answers(), "cloudformation": {"list_stack_resources": stack_resources},
        "lambda": {"invoke": invoke}, "customer-profiles": {"search_profiles": search},
    })
    session.made = lambda operation: [parameters for name, parameters in calls if name == operation]

    return session


@pytest.fixture
def script(monkeypatch):
    module = load_handler("scripts/sign_up_customer.py")
    module.slept = []
    monkeypatch.setattr(module.time, "sleep", module.slept.append)

    return module


def _sign_up(script, session, *arguments):
    return script.sign_up(script.parse_arguments([NUMBER, "--first-name", "Ana", *arguments]), session=session)


def test_a_number_is_signed_up_by_the_function_behind_the_sign_up_tool(script, capsys):
    session = _session()

    result = _sign_up(script, session, "--last-name", "García")

    # The function of the sign-up stack, with what the agent gives the tool.
    assert session.made("list_stack_resources") == [{"StackName": "SignUpStack"}]
    (invoked,) = session.made("invoke")

    assert invoked["FunctionName"] == FUNCTION
    assert json.loads(invoked["Payload"]) == {"customer_address": NUMBER, "first_name": "Ana", "last_name": "García"}

    # It ends when a look-up by the number, in the domain of the instance, finds the account.
    assert session.made("search_profiles") == [{"DomainName": DOMAIN, "KeyName": "_phone", "Values": [NUMBER]}]
    assert result == {"answer": ANSWER, "shows": True} and script.slept == []

    said = capsys.readouterr().out

    assert "Ana has account 40123456; chargers: Garage, Driveway" in said
    assert "a look-up by the number finds the account" in said and "!!" not in said


def test_a_last_name_is_not_needed(script):
    session = _session()

    _sign_up(script, session)

    assert json.loads(session.made("invoke")[0]["Payload"]) == {"customer_address": NUMBER, "first_name": "Ana"}


def test_it_waits_until_the_look_up_shows_the_account(script):
    """Customer Profiles can take a moment: a call placed before would not be a customer's."""
    without = dict(ANA)
    del without["AccountNumber"]
    session = _session(searches=([], [without], [ANA]))

    result = _sign_up(script, session)

    assert result["shows"] is True and len(session.made("search_profiles")) == 3
    assert script.slept == [script.SECONDS_BETWEEN_ATTEMPTS] * 2


@pytest.mark.parametrize("found, said", [
    ([], "(0 profiles: none)"),
    # The flow of a call takes one profile for a number: two is no customer.
    ([ANA, dict(ANA, ProfileId="b" * 32)], "(2 profiles: "),
    ([dict(ANA, AccountNumber="49999999")], "account 49999999"),
])
def test_an_account_that_does_not_show_is_said_and_the_script_fails(script, capsys, monkeypatch, found, said):
    session = _session(searches=(found,))

    result = _sign_up(script, session)

    assert result["shows"] is False and len(session.made("search_profiles")) == script.CHECK_ATTEMPTS
    assert script.slept == [script.SECONDS_BETWEEN_ATTEMPTS] * (script.CHECK_ATTEMPTS - 1)

    out = capsys.readouterr().out

    assert f"!! A look-up by {NUMBER} does not show the account yet" in out and said in out

    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=lambda region_name: _session(searches=(found,))))

    assert script.main([NUMBER, "--first-name", "Ana"]) == 1


def test_the_script_ends_well_when_the_account_shows(script, monkeypatch):
    asked = []

    def open_session(region_name):
        asked.append(region_name)

        return _session()

    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=open_session))

    assert script.main([NUMBER, "--first-name", "Ana", "--region", "eu-west-2"]) == 0 and asked == ["eu-west-2"]


def test_a_number_that_had_an_account_keeps_it(script, capsys):
    session = _session(answer={**ANSWER, "status": "ALREADY_REGISTERED"})

    assert _sign_up(script, session)["shows"] is True
    assert "Ana already had account 40123456" in capsys.readouterr().out


@pytest.mark.parametrize("answer", [
    {"status": "NAME_NEEDED", "reason": "Ask the customer for their name."},
    {"status": "REGISTRATION_ERROR", "reason": "no table"},
])
def test_a_tool_that_does_not_register_stops_the_script(script, answer):
    session = _session(answer=answer)

    with pytest.raises(SystemExit) as stopped:
        _sign_up(script, session)

    assert "The number was not signed up" in str(stopped.value) and answer["reason"] in str(stopped.value)
    assert session.made("search_profiles") == []


def test_a_function_that_fails_stops_the_script(script):
    session = _session(function_error="Unhandled")

    with pytest.raises(SystemExit) as stopped:
        _sign_up(script, session)

    assert "The sign-up function failed" in str(stopped.value) and "boom" in str(stopped.value)


def test_the_function_and_the_stack_can_be_named(script):
    session = _session()

    _sign_up(script, session, "--function", "my-function")

    assert session.made("list_stack_resources") == [] and session.made("invoke")[0]["FunctionName"] == "my-function"

    session = _session()

    _sign_up(script, session, "--stack", "MySignUp")

    assert session.made("list_stack_resources") == [{"StackName": "MySignUp"}]


@pytest.mark.parametrize("resources, said", [
    ([], "has 0 functions"),
    ([("FuncRegisterCustomerServiceRole5E6F7A8B", "AWS::IAM::Role", "a-role"), ("Other1234", "AWS::Lambda::Function", "other")], "has 0 functions"),
    ([("FuncRegisterCustomer1A2B3C4D", "AWS::Lambda::Function", FUNCTION), ("FuncRegisterCustomerV2ABCD", "AWS::Lambda::Function", "two")], "has 2 functions"),
    (ClientError({"Error": {"Code": "ValidationError", "Message": "Stack with id SignUpStack does not exist"}}, "ListStackResources"), "could not be read"),
])
def test_a_stack_without_one_sign_up_function_stops_the_script_before_anything_changes(script, resources, said):
    session = _session(resources=resources)

    with pytest.raises(SystemExit) as stopped:
        _sign_up(script, session)

    assert said in str(stopped.value) and "--function" in str(stopped.value)
    assert session.made("invoke") == []


@pytest.mark.parametrize("number", ["34600000001", "+34 600 000 001", "ana", ""])
def test_only_a_phone_number_is_taken(script, number):
    with pytest.raises(SystemExit) as stopped:
        script.sign_up(script.parse_arguments([number, "--first-name", "Ana"]), session=StandInSession())

    assert "+34600000000" in str(stopped.value)


def test_the_script_says_what_stopped_it(script, monkeypatch):
    refused = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "Invoke")

    def invoke(**_):
        raise refused

    session = _session()
    session.client("lambda")._answers["invoke"] = invoke
    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=lambda region_name: session))

    with pytest.raises(SystemExit) as stopped:
        script.main([NUMBER, "--first-name", "Ana"])

    assert "Stopped: " in str(stopped.value) and "not allowed" in str(stopped.value)
