#!/usr/bin/env python3
"""What the deployment remembers of a phone number's last call.

    python scripts/last_call.py +34600000001
    python scripts/last_call.py +34600000001 --says ChargerDoctor
    python scripts/last_call.py +34600000001 --days-ago 1 --set "ChargerDoctor: The Driveway charger was restarted for error E008."

The sample remembers each customer's last call (``ConnectPatternProps.CallMemory``):
when an agent ends a call or passes the caller to a person, the flow writes
the date, the experience and the reason the agent gave in one attribute of
the caller's customer profile, and the agents of the next call are given it.

Without an option, the script prints what is kept for the number.

``--says`` ends the script with 1 unless what is kept has those words. It
looks for a moment before it gives up: the flow writes as the call ends, and
Customer Profiles can take a moment to show a change. The call tests use it
to check that a call was written down (``assets/call_tests``).

``--set`` writes an entry as the flow would, dated today or ``--days-ago``,
and waits until it shows. The call tests use it to prepare a customer who
has called before.

``scripts/forget_customer.py`` removes what is kept, with the account.

It needs the AWS credentials you deploy with.
"""

import argparse
import datetime
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import diagnose_call as diagnosis
import forget_customer

# The profile attribute the sample keeps the last call in.
DEFAULT_ATTRIBUTE = forget_customer.LAST_CALL_ATTRIBUTE

# What a profile attribute holds at most.
LONGEST = 255

# Customer Profiles can take a moment to show a change in a search.
CHECK_ATTEMPTS = 10
SECONDS_BETWEEN_ATTEMPTS = 2


def kept_for(profiles, domain, number, attribute):
    """(the one profile of the number, what it keeps of the last call). The
    profile is None when the number has none, or several."""
    found = forget_customer.profiles_of(profiles, domain, number)

    if len(found) != 1:
        return None, None

    return found[0], (found[0].get("Attributes") or {}).get(attribute) or None


def until(holds, look):
    """Look until ``holds`` is true of what was seen, a few times. Returns
    what was seen last."""
    seen = look()

    for _ in range(CHECK_ATTEMPTS - 1):
        if holds(seen):
            break

        time.sleep(SECONDS_BETWEEN_ATTEMPTS)
        seen = look()

    return seen


def last_call(arguments, session=None):
    """Returns what is kept for the number, and whether it is what was asked for."""
    number = arguments.number

    if not forget_customer.PHONE_NUMBER.match(number):
        sys.exit(f"'{number}' is not a phone number as a caller's phone sends it: + and the digits, like +34600000000.")

    session = session or boto3.Session(region_name=arguments.region)
    profiles = session.client("customer-profiles")

    report = diagnosis.Report()
    instance = diagnosis.find_instance(report, session.client("connect"), arguments.instance)
    domain = diagnosis.customer_profiles_domain(instance)

    def look():
        return kept_for(profiles, domain, number, arguments.attribute)

    report.section(f"The last call of {number}")
    wanted = None

    if arguments.set:
        profile, _ = look()

        if not profile:
            sys.exit(f"{number} does not have one customer profile to write on. Sign it up first (scripts/sign_up_customer.py).")

        day = datetime.datetime.now(datetime.timezone.utc).date() - datetime.timedelta(days=arguments.days_ago)
        wanted = f"{day.isoformat()} {' '.join(arguments.set.split())}"[:LONGEST]
        profiles.update_profile(DomainName=domain, ProfileId=profile["ProfileId"], Attributes={arguments.attribute: wanted})
        _, kept = until(lambda seen: seen[1] == wanted, look)
    elif arguments.says:
        _, kept = until(lambda seen: arguments.says.lower() in (seen[1] or "").lower(), look)
    else:
        _, kept = look()

    report.line(kept or "nothing is kept: the number has not called, has not got one profile, or its last call was not written down")

    if wanted is not None and kept != wanted:
        report.finding("What was written does not show yet: a call placed now would not be told it.")

        return {"kept": kept, "as_asked": False}

    if arguments.says and arguments.says.lower() not in (kept or "").lower():
        report.finding(f"It does not say '{arguments.says}'.")

        return {"kept": kept, "as_asked": False}

    return {"kept": kept, "as_asked": True}


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="What the deployment remembers of a phone number's last call.")
    parser.add_argument("number", help="the phone number, as a caller's phone sends it: +34600000000")
    parser.add_argument("--says", help="end with 1 unless what is kept has these words")
    parser.add_argument("--set", help="write this as the last call, after its date: \"<experience>: <what was done>\"")
    parser.add_argument("--days-ago", type=int, default=0, help="with --set: how many days ago the call was (default: today)")
    parser.add_argument("--attribute", default=DEFAULT_ATTRIBUTE, help="the profile attribute the last call is kept in (default: %(default)s)")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=diagnosis.DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")

    return parser.parse_args(argv)


def main(argv=None):
    try:
        return 0 if last_call(parse_arguments(argv))["as_asked"] else 1
    except (ClientError, BotoCoreError) as error:
        sys.exit(f"Stopped: {error}")


if __name__ == "__main__":
    sys.exit(main())
