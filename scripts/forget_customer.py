#!/usr/bin/env python3
"""Make a phone number a caller without an account again, to sign it up once more.

    python scripts/forget_customer.py +34600000000
    python scripts/forget_customer.py +34600000000 --dry-run
    python scripts/forget_customer.py +34600000000 --delete-profile

In the sample, signing up puts an account number and the caller's name on the
customer profile of the number they call from, and gives the account two
chargers (``assets/sign_up/tool``). This script takes that back. It removes
the account's chargers from the chargers table, and then the account number
and the name from the profile, with what the deployment remembers of the
customer's last call. The next call from the number is the call of
someone who has not signed up: the sign-up agent answers it and asks for a
name.

The profile itself stays. Connect keeps one for every number that has
called, so this is what a caller who never signed up looks like.
``--delete-profile`` deletes the profile too, with the contact records
Connect attached to it: the number is then one the deployment has never
heard from, which is what the very first call from a number is like.

``--dry-run`` shows what the number has (its profiles, the account, the
chargers) and changes nothing.

A run that stops halfway is finished by running it again: the chargers go
first, and the account number that leads to them goes last.

The chargers table is found in the shared stack of the sample
(``--stack``, or name the table with ``--table``).

It needs the AWS credentials you deploy with.
"""

import argparse
import re
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import diagnose_call as diagnosis

DEFAULT_STACK = "AgenticConnectStack"

# How the shared stack calls the chargers table (stacks/shared_stack.py);
# CloudFormation adds eight characters to it.
TABLE_LOGICAL_ID = "ChargersTable"

# A number as the caller's phone sends it, which is how a profile keeps it.
PHONE_NUMBER = re.compile(r"^\+[1-9]\d{6,14}$")

# What signing up writes on a profile. The name goes too: the sign-up agent
# is told the name on the profile, and would not ask for one it already has.
SIGNED_UP_WITH = ("AccountNumber", "FirstName", "LastName")

# The profile attribute the sample keeps a customer's last call in
# (``ConnectPatternProps.CallMemory``): a customer who is forgotten has not called.
LAST_CALL_ATTRIBUTE = "LastContact"

# Customer Profiles can take a moment to show a change in a search.
CHECK_ATTEMPTS = 5
SECONDS_BETWEEN_ATTEMPTS = 2


def profiles_of(profiles, domain, number):
    """Every customer profile that has the number."""
    return profiles.search_profiles(DomainName=domain, KeyName="_phone", Values=[number]).get("Items", [])


def described(profile):
    name = " ".join(profile[field] for field in ("FirstName", "LastName") if profile.get(field))
    account = f"account {profile['AccountNumber']}" if profile.get("AccountNumber") else "no account"

    last_call = (profile.get("Attributes") or {}).get(LAST_CALL_ATTRIBUTE)

    return f"{profile['ProfileId']}: {name or 'no name'}, {account}" + (f"; last call: {last_call}" if last_call else "")


def chargers_table(cloudformation, stack):
    """The name of the chargers table: a resource of the sample's shared stack."""
    try:
        tables = [
            resource.get("PhysicalResourceId")
            for resource in diagnosis.pages(cloudformation, "list_stack_resources", "StackResourceSummaries", StackName=stack)
            if resource["ResourceType"] == "AWS::DynamoDB::Table" and resource["LogicalResourceId"].startswith(TABLE_LOGICAL_ID)
        ]
    except ClientError as error:
        sys.exit(f"The chargers table was not found: stack {stack} could not be read ({error}). "
                 "Name the shared stack with --stack, or the table with --table.")

    if len(tables) != 1 or not tables[0]:
        sys.exit(f"The chargers table was not found: stack {stack} has {len(tables)} tables called {TABLE_LOGICAL_ID}…. "
                 "Name the table with --table.")

    return tables[0]


def chargers_of(dynamodb, table, account_number):
    return list(diagnosis.pages(
        dynamodb, "query", "Items",
        TableName=table,
        KeyConditionExpression="AccountNumber = :account",
        ExpressionAttributeValues={":account": {"S": account_number}},
    ))


def charger_name(charger):
    name = charger.get("name", {}).get("S")

    return f"{charger['ChargerId']['S']} ({name})" if name else charger["ChargerId"]["S"]


def forget(arguments, session=None):
    """Returns what was found: the profiles of the number, the chargers of
    their accounts and, after a change, what the number still shows that it
    should not (``left``, empty when the change can be seen)."""
    number = arguments.number

    if not PHONE_NUMBER.match(number):
        sys.exit(f"'{number}' is not a phone number as a caller's phone sends it: + and the digits, like +34600000000.")

    session = session or boto3.Session(region_name=arguments.region)
    profiles = session.client("customer-profiles")

    report = diagnosis.Report()
    instance = diagnosis.find_instance(report, session.client("connect"), arguments.instance)
    domain = diagnosis.customer_profiles_domain(instance)

    report.section(f"Customer profiles of {number}")
    found = profiles_of(profiles, domain, number)
    result = {"profiles": found, "chargers": [], "left": []}

    if not found:
        report.line("None: the deployment has never heard from this number, or has forgotten it. Nothing to do.")
        return result

    table, dynamodb = arguments.table, None
    changed = False

    for profile in found:
        report.line(described(profile))
        account = profile.get("AccountNumber")

        if account:
            # Found when it is first needed: a number without an account
            # can be looked at where there is no chargers table.
            table = table or chargers_table(session.client("cloudformation"), arguments.stack)
            dynamodb = dynamodb or session.client("dynamodb")
            chargers = chargers_of(dynamodb, table, account)
            result["chargers"] += chargers

            # The chargers first: without the account number on the profile
            # a second run would not find the ones a first run left behind.
            if not arguments.dry_run:
                for charger in chargers:
                    dynamodb.delete_item(
                        TableName=table, Key={"AccountNumber": {"S": account}, "ChargerId": charger["ChargerId"]},
                    )

            names = ", ".join(charger_name(charger) for charger in chargers)
            report.line(f"   chargers in {table}: {names or 'none'}{'' if arguments.dry_run or not chargers else ' → removed'}")

        if arguments.dry_run:
            continue

        if arguments.delete_profile:
            profiles.delete_profile(DomainName=domain, ProfileId=profile["ProfileId"])
            report.line("   → profile deleted")
            changed = True
        elif account:
            # An empty string removes the value a profile has.
            remembered = (profile.get("Attributes") or {}).get(LAST_CALL_ATTRIBUTE)
            profiles.update_profile(
                DomainName=domain, ProfileId=profile["ProfileId"], **{field: "" for field in SIGNED_UP_WITH},
                **({"Attributes": {LAST_CALL_ATTRIBUTE: ""}} if remembered else {}),
            )
            report.line(f"   → account number{', name and last call' if remembered else ' and name'} removed from the profile")
            changed = True
        else:
            report.line("   nothing to forget: this is a caller who has not signed up")

    if arguments.dry_run:
        report.line("Nothing was changed (--dry-run).")
    elif changed:
        result["left"] = check(report, profiles, domain, number, arguments.delete_profile)

    return result


def check(report, profiles, domain, number, deleted):
    """Look the number up again, as the flow of its next call will. Returns
    the profiles that still show what was removed."""
    report.section("Check")

    for attempt in range(CHECK_ATTEMPTS):
        if attempt:
            time.sleep(SECONDS_BETWEEN_ATTEMPTS)

        left = [profile for profile in profiles_of(profiles, domain, number) if deleted or profile.get("AccountNumber")]

        if not left:
            report.line(
                f"No profile has {number} now: its next call is a first call." if deleted else
                f"{number} has no account now: its next call is the call of someone who has not signed up."
            )

            return []

    report.finding(
        f"{number} still shows {', '.join(described(profile) for profile in left)}. "
        "A search can be behind for a moment: run the script again with --dry-run to look."
    )

    return left


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="Make a phone number a caller without an account again.")
    parser.add_argument("number", help="the phone number to forget, as a caller's phone sends it: +34600000000")
    parser.add_argument("--dry-run", action="store_true", help="show what the number has, and change nothing")
    parser.add_argument("--delete-profile", action="store_true",
                        help="delete the customer profile too: the number is then one that has never called")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=diagnosis.DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")
    parser.add_argument("--stack", default=DEFAULT_STACK,
                        help="the stack that has the chargers table (default: %(default)s)")
    parser.add_argument("--table", help="the name of the chargers table, instead of finding it in --stack")

    return parser.parse_args(argv)


def main(argv=None):
    try:
        return 1 if forget(parse_arguments(argv))["left"] else 0
    except (ClientError, BotoCoreError) as error:
        sys.exit(f"Stopped: {error}\nWhat was not done is done by running the script again.")


if __name__ == "__main__":
    sys.exit(main())
