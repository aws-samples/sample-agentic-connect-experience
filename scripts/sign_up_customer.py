#!/usr/bin/env python3
"""Give a phone number an account without a call, as the sign-up agent would.

    python scripts/sign_up_customer.py +34600000001 --first-name Ana --last-name García

In the sample, the sign-up agent registers a caller with one tool
(``assets/sign_up/tool``). This script runs the function behind that tool
with the same arguments the agent gives it: the customer profile of the
number gets an account number and the name, and the account gets its two
chargers, one of them stopped by an error.

It then looks the number up until the account shows, as the contact flow of
the next call will: Customer Profiles can take a moment to show a change. So
a call that is placed when the script has ended finds a customer. The call
tests use it to prepare one (``assets/call_tests``).

``scripts/forget_customer.py`` takes the account away again.

The function is found in the stack of the sign-up experience (``--stack``,
or name the function with ``--function``). It needs the AWS credentials you
deploy with.
"""

import argparse
import json
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import diagnose_call as diagnosis
import forget_customer

DEFAULT_STACK = "SignUpStack"

# How the stack calls the function of the sign-up tool (stacks/sign_up_stack.py);
# CloudFormation adds eight characters to it.
FUNCTION_LOGICAL_ID = "FuncRegisterCustomer"

REGISTERED = ("REGISTERED", "ALREADY_REGISTERED")

# Customer Profiles can take a moment to show a change in a search.
CHECK_ATTEMPTS = 10
SECONDS_BETWEEN_ATTEMPTS = 2


def register_function(cloudformation, stack):
    """The name of the function behind the sign-up tool: a resource of the
    stack of the sign-up experience."""
    try:
        functions = [
            resource.get("PhysicalResourceId")
            for resource in diagnosis.pages(cloudformation, "list_stack_resources", "StackResourceSummaries", StackName=stack)
            if resource["ResourceType"] == "AWS::Lambda::Function" and resource["LogicalResourceId"].startswith(FUNCTION_LOGICAL_ID)
        ]
    except ClientError as error:
        sys.exit(f"The sign-up function was not found: stack {stack} could not be read ({error}). "
                 "Name the stack with --stack, or the function with --function.")

    if len(functions) != 1 or not functions[0]:
        sys.exit(f"The sign-up function was not found: stack {stack} has {len(functions)} functions called {FUNCTION_LOGICAL_ID}…. "
                 "Name the function with --function.")

    return functions[0]


def register(functions, function, number, first_name, last_name):
    """Run the sign-up tool. Returns what it answers."""
    arguments = {"customer_address": number, "first_name": first_name, **({"last_name": last_name} if last_name else {})}
    answer = functions.invoke(FunctionName=function, Payload=json.dumps(arguments).encode())
    payload = json.loads(answer["Payload"].read() or b"{}")

    if answer.get("FunctionError"):
        sys.exit(f"The sign-up function failed: {diagnosis.short(payload, 600)}")

    return json.loads(payload["body"]) if isinstance(payload.get("body"), str) else payload


def sign_up(arguments, session=None):
    """Returns what the tool answered and whether a look-up by the number
    shows the account."""
    number = arguments.number

    if not forget_customer.PHONE_NUMBER.match(number):
        sys.exit(f"'{number}' is not a phone number as a caller's phone sends it: + and the digits, like +34600000000.")

    session = session or boto3.Session(region_name=arguments.region)

    report = diagnosis.Report()
    instance = diagnosis.find_instance(report, session.client("connect"), arguments.instance)
    function = arguments.function or register_function(session.client("cloudformation"), arguments.stack)

    report.section(f"Signing {number} up")
    answer = register(session.client("lambda"), function, number, arguments.first_name, arguments.last_name)

    if answer.get("status") not in REGISTERED:
        sys.exit(f"The number was not signed up: {diagnosis.short(answer, 600)}")

    chargers = ", ".join(charger.get("name", "?") for charger in answer.get("chargers", [])) or "none"
    already = "already had" if answer["status"] == "ALREADY_REGISTERED" else "has"
    report.line(f"{answer.get('first_name')} {already} account {answer['account_number']}; chargers: {chargers}")

    profiles = session.client("customer-profiles")
    domain = diagnosis.customer_profiles_domain(instance)
    shows = False

    for attempt in range(CHECK_ATTEMPTS):
        if attempt:
            time.sleep(SECONDS_BETWEEN_ATTEMPTS)

        found = forget_customer.profiles_of(profiles, domain, number)
        shows = len(found) == 1 and found[0].get("AccountNumber") == answer["account_number"]

        if shows:
            report.line("a look-up by the number finds the account: the next call from it is a customer's")
            break
    else:
        report.finding(
            f"A look-up by {number} does not show the account yet "
            f"({len(found)} profiles: {', '.join(forget_customer.described(profile) for profile in found) or 'none'}). "
            "A call placed now would not be a customer's."
        )

    return {"answer": answer, "shows": shows}


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser(description="Give a phone number an account without a call.")
    parser.add_argument("number", help="the phone number, as a caller's phone sends it: +34600000000")
    parser.add_argument("--first-name", required=True, help="the customer's first name")
    parser.add_argument("--last-name", help="the customer's last name")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--instance", default=diagnosis.DEFAULT_INSTANCE_ALIAS,
                        help="alias of the Connect instance, or how it starts (default: %(default)s)")
    parser.add_argument("--stack", default=DEFAULT_STACK,
                        help="the stack that has the sign-up function (default: %(default)s)")
    parser.add_argument("--function", help="the name of the sign-up function, instead of finding it in --stack")

    return parser.parse_args(argv)


def main(argv=None):
    try:
        return 0 if sign_up(parse_arguments(argv))["shows"] else 1
    except (ClientError, BotoCoreError) as error:
        sys.exit(f"Stopped: {error}")


if __name__ == "__main__":
    sys.exit(main())
