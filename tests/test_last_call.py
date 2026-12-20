"""Tests of ``scripts/last_call.py``.

No AWS call is made. As in ``test_diagnose_call.py``, the stand-in clients
check every call and every answer against the API model that ships with boto3.
"""

import datetime
import types

import pytest
from botocore.exceptions import ClientError

from conftest import load_handler
from test_diagnose_call import StandInSession, _connect_answers

NUMBER = "+34600000001"
DOMAIN = "amazon-connect-agentic-connect-experience-0a1b2c3d-domain"
KEPT = "2026-12-18 ChargerDoctor: The Driveway charger was restarted for error E008."
ANA = {"ProfileId": "a" * 32, "PhoneNumber": NUMBER, "FirstName": "Ana", "AccountNumber": "40123456"}


class Profiles:
    """Customer profiles that keep what is written on them. ``lag`` is how
    many look-ups go on showing a profile as it was before it was written on."""

    def __init__(self, profiles=(), lag=0):
        self.profiles = [dict(profile) for profile in profiles]
        self.lag, self.as_it_was, self.calls = lag, None, []

    def _search(self, **parameters):
        self.calls.append(("search_profiles", parameters))
        profiles = self.profiles

        if self.as_it_was is not None and self.lag:
            self.lag -= 1
            profiles = self.as_it_was

        return {"Items": [dict(profile) for profile in profiles if profile.get("PhoneNumber") in parameters["Values"]]}

    def _update(self, ProfileId, Attributes, **parameters):
        self.calls.append(("update_profile", {"ProfileId": ProfileId, "Attributes": Attributes, **parameters}))
        self.as_it_was = [dict(profile) for profile in self.profiles]
        profile = next(profile for profile in self.profiles if profile["ProfileId"] == ProfileId)
        profile["Attributes"] = {**(profile.get("Attributes") or {}), **Attributes}

        return {"ProfileId": ProfileId}

    def made(self, operation):
        return [parameters for name, parameters in self.calls if name == operation]

    def session(self):
        return StandInSession(**{
            "connect": _connect_answers(),
            "customer-profiles": {"search_profiles": self._search, "update_profile": self._update},
        })


@pytest.fixture
def script(monkeypatch):
    module = load_handler("scripts/last_call.py")
    module.slept = []
    monkeypatch.setattr(module.time, "sleep", module.slept.append)

    return module


def _last_call(script, profiles, *arguments):
    return script.last_call(script.parse_arguments([NUMBER, *arguments]), session=profiles.session())


def test_what_is_kept_of_a_numbers_last_call_is_shown(script, capsys):
    profiles = Profiles([dict(ANA, Attributes={"LastContact": KEPT, "Plan": "home"})])

    assert _last_call(script, profiles) == {"kept": KEPT, "as_asked": True}
    # One look-up, by the number, in the domain of the instance.
    assert profiles.calls == [("search_profiles", {"DomainName": DOMAIN, "KeyName": "_phone", "Values": [NUMBER]})]
    assert f"== The last call of {NUMBER}\n   {KEPT}" in capsys.readouterr().out


@pytest.mark.parametrize("there", [[], [ANA], [dict(ANA, Attributes={"Plan": "home"})],
                                   # The flow of a call takes one profile for a number.
                                   [dict(ANA, Attributes={"LastContact": KEPT}), dict(ANA, ProfileId="b" * 32)]])
def test_a_number_nothing_is_kept_for_is_said(script, capsys, there):
    assert _last_call(script, Profiles(there)) == {"kept": None, "as_asked": True}
    assert "nothing is kept" in capsys.readouterr().out


def test_it_can_be_asked_whether_the_last_call_says_something(script, capsys):
    profiles = Profiles([dict(ANA, Attributes={"LastContact": KEPT})])

    assert _last_call(script, profiles, "--says", "chargerdoctor")["as_asked"] is True
    assert script.slept == [] and "!!" not in capsys.readouterr().out


def test_it_waits_for_a_call_that_has_just_ended_to_show(script):
    """The flow writes as the call ends, and a look-up can be behind."""
    profiles = Profiles([ANA], lag=2)
    profiles._update(ANA["ProfileId"], {"LastContact": KEPT})
    profiles.calls.clear()

    assert _last_call(script, profiles, "--says", "ChargerDoctor") == {"kept": KEPT, "as_asked": True}
    assert len(profiles.made("search_profiles")) == 3 and script.slept == [script.SECONDS_BETWEEN_ATTEMPTS] * 2


@pytest.mark.parametrize("there", [[ANA], [dict(ANA, Attributes={"LastContact": "2026-12-18 Orders: Two pizzas."})]])
def test_a_last_call_that_does_not_say_it_fails_the_script(script, capsys, monkeypatch, there):
    profiles = Profiles(there)

    result = _last_call(script, profiles, "--says", "ChargerDoctor")

    assert result["as_asked"] is False and len(profiles.made("search_profiles")) == script.CHECK_ATTEMPTS
    assert "!! It does not say 'ChargerDoctor'." in capsys.readouterr().out

    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=lambda region_name: Profiles(there).session()))

    assert script.main([NUMBER, "--says", "ChargerDoctor"]) == 1
    assert script.main([NUMBER]) == 0


def test_a_last_call_can_be_written_as_the_flow_would(script, capsys):
    profiles = Profiles([dict(ANA, Attributes={"Plan": "home"})], lag=1)
    yesterday = (datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=1)).isoformat()

    result = _last_call(script, profiles, "--days-ago", "1", "--set", "ChargerDoctor:  The charger\nwas restarted.")

    wanted = f"{yesterday} ChargerDoctor: The charger was restarted."

    assert profiles.made("update_profile") == [{"DomainName": DOMAIN, "ProfileId": ANA["ProfileId"], "Attributes": {"LastContact": wanted}}]
    # What else the profile has stays, and the script ends when a look-up shows what was written.
    assert profiles.profiles[0]["Attributes"] == {"Plan": "home", "LastContact": wanted}
    assert result == {"kept": wanted, "as_asked": True} and script.slept == [script.SECONDS_BETWEEN_ATTEMPTS]
    assert wanted in capsys.readouterr().out


def test_an_entry_is_dated_today_and_fits_a_profile_attribute(script):
    profiles = Profiles([ANA])
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()

    result = _last_call(script, profiles, "--set", "Orders: " + "pizza " * 80)

    assert result["kept"].startswith(f"{today} Orders: pizza pizza") and len(result["kept"]) == 255


def test_what_was_written_and_does_not_show_fails_the_script(script, capsys):
    profiles = Profiles([ANA], lag=99)

    result = _last_call(script, profiles, "--set", "Orders: Two pizzas.")

    assert result == {"kept": None, "as_asked": False}
    assert "!! What was written does not show yet" in capsys.readouterr().out


@pytest.mark.parametrize("there", [[], [ANA, dict(ANA, ProfileId="b" * 32)]])
def test_a_last_call_cannot_be_written_for_a_number_without_one_profile(script, there):
    profiles = Profiles(there)

    with pytest.raises(SystemExit) as stopped:
        _last_call(script, profiles, "--set", "Orders: Two pizzas.")

    assert "does not have one customer profile" in str(stopped.value) and profiles.made("update_profile") == []


def test_another_attribute_can_be_named(script):
    profiles = Profiles([dict(ANA, Attributes={"LastCall": KEPT})])

    assert _last_call(script, profiles, "--attribute", "LastCall")["kept"] == KEPT
    assert _last_call(script, profiles)["kept"] is None


@pytest.mark.parametrize("number", ["34600000001", "+34 600 000 001", "ana"])
def test_only_a_phone_number_is_taken(script, number):
    with pytest.raises(SystemExit) as stopped:
        script.last_call(script.parse_arguments([number]), session=StandInSession())

    assert "+34600000000" in str(stopped.value)


def test_the_script_says_what_stopped_it(script, monkeypatch):
    def refused(**_):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "not allowed"}}, "SearchProfiles")

    session = StandInSession(**{"connect": _connect_answers(), "customer-profiles": {"search_profiles": refused}})
    monkeypatch.setattr(script, "boto3", types.SimpleNamespace(Session=lambda region_name: session))

    with pytest.raises(SystemExit) as stopped:
        script.main([NUMBER])

    assert "Stopped: " in str(stopped.value) and "not allowed" in str(stopped.value)
