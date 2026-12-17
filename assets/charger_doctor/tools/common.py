"""Shared by the charger doctor tools.

The "chargers" behind these tools are simulated: rows in a DynamoDB table,
keyed by the customer's phone number. The first time a customer is looked up,
a charger with a fault is registered for them, so that any caller can try the
whole conversation (diagnose, explain, reboot, verify) with no set-up.
"""

import json
import os
from datetime import datetime, timezone

import boto3

table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])

# What a newly registered demo charger looks like: stopped by error E008
# ("Meter communication lost. Restart the charger." in the knowledge base).
DEMO_CHARGER = {
    "model": "HomeCharge 11",
    "firmware_version": "3.2.1",
    "state": "ERROR",
    "error_code": "E008",
}


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tool_input(event: dict) -> dict:
    """The tool arguments, whether they arrive as the event or as a JSON body."""
    return json.loads(event["body"]) if isinstance(event.get("body"), str) else event


def tool_result(result: dict) -> dict:
    return {"statusCode": 200, "body": json.dumps(result)}


def find_charger(customer_address: str):
    return table.get_item(Key={"CustomerAddress": customer_address}).get("Item")


def register_demo_charger(customer_address: str) -> dict:
    digits = "".join(character for character in customer_address if character.isdigit())

    charger = {
        "CustomerAddress": customer_address,
        "charger_id": f"EVC-{digits[-4:] or '0000'}",
        "last_seen": now(),
        **DEMO_CHARGER,
    }

    table.put_item(Item=charger)

    return charger
