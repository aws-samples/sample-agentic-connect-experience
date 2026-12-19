"""MCP tool REGISTER_CUSTOMER: makes the caller a customer.

Connect keeps a customer profile for every number that has called: it makes
one out of the record of the first call. So a profile alone does not make a
customer. What does, in this sample, is an account number on the profile and
chargers under that account. This tool gives the caller both: it puts a new
account number and their name on the profile of their number (or creates the
profile, if the number has none yet), and adds the account's chargers.

The chargers are simulated. Every new account gets the same two, one of them
stopped by an error, so that a new customer has something to call about.
"""

import json
import os
import secrets
from datetime import datetime, timezone

import boto3

profiles = boto3.client("customer-profiles")
table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])

DOMAIN_NAME = os.environ["DOMAIN_NAME"]

# The second one is stopped by error E008 ("Meter communication lost. Restart
# the charger." in the knowledge base).
DEMO_CHARGERS = (
    {"name": "Garage", "model": "HomeCharge 11", "firmware_version": "3.2.1", "state": "READY"},
    {"name": "Driveway", "model": "HomeCharge 22", "firmware_version": "3.2.1", "state": "ERROR", "error_code": "E008"},
)


def tool_input(event: dict) -> dict:
    """The tool arguments, whether they arrive as the event or as a JSON body."""
    return json.loads(event["body"]) if isinstance(event.get("body"), str) else event


def tool_result(result: dict) -> dict:
    return {"statusCode": 200, "body": json.dumps(result)}


def new_account_number() -> str:
    """Eight digits that do not start with a zero."""
    return str(secrets.randbelow(90_000_000) + 10_000_000)


def chargers_of(account_number: str) -> list:
    return table.query(
        KeyConditionExpression="AccountNumber = :account",
        ExpressionAttributeValues={":account": account_number},
    )["Items"]


def add_demo_chargers(account_number: str) -> list:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    chargers = [
        {"AccountNumber": account_number, "ChargerId": f"EVC-{account_number[-4:]}-{number}", "last_seen": now, **charger}
        for number, charger in enumerate(DEMO_CHARGERS, start=1)
    ]

    for charger in chargers:
        table.put_item(Item=charger)

    return chargers


def handler(event, context):
    try:
        arguments = tool_input(event)
        phone_number = (arguments.get("customer_address") or "").strip()
        first_name = (arguments.get("first_name") or "").strip()
        last_name = (arguments.get("last_name") or "").strip()

        if not phone_number.startswith("+"):
            return tool_result({"status": "NO_PHONE_NUMBER", "reason": "Pass the customer_address variable as it is."})

        if not first_name:
            return tool_result({"status": "NAME_NEEDED", "reason": "Ask the customer for their name."})

        found = profiles.search_profiles(DomainName=DOMAIN_NAME, KeyName="_phone", Values=[phone_number]).get("Items", [])
        registered = next((profile for profile in found if profile.get("AccountNumber")), None)

        if registered:
            status, account_number = "ALREADY_REGISTERED", registered["AccountNumber"]
            first_name = registered.get("FirstName") or first_name
        else:
            status, account_number = "REGISTERED", new_account_number()
            name = {"FirstName": first_name, **({"LastName": last_name} if last_name else {})}

            if found:
                # The profile Connect made for the number when it first called.
                profiles.update_profile(
                    DomainName=DOMAIN_NAME, ProfileId=found[0]["ProfileId"], AccountNumber=account_number, **name,
                )
            else:
                profiles.create_profile(
                    DomainName=DOMAIN_NAME, PhoneNumber=phone_number, AccountNumber=account_number, **name,
                )

        chargers = chargers_of(account_number) or add_demo_chargers(account_number)

        return tool_result({
            "status": status,
            "account_number": account_number,
            "first_name": first_name,
            "chargers": [{"name": charger["name"], "model": charger["model"]} for charger in chargers],
        })
    except Exception as e:
        return tool_result({"status": "REGISTRATION_ERROR", "reason": str(e)})
