"""Shared by the charger doctor tools.

The chargers behind these tools are rows in a DynamoDB table: the chargers of
each account, with what each one last reported. An account gets its chargers
when the customer signs up (``assets/sign_up/tool``). They are simulated:
nothing is plugged in anywhere.
"""

import json
import os
from datetime import datetime, timezone

import boto3

table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])

# What the agent's account number variable reads when the number the customer
# calls from has no account (connect_pattern/prompts.py).
NO_VALUE = "(none)"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tool_input(event: dict) -> dict:
    """The tool arguments, whether they arrive as the event or as a JSON body."""
    return json.loads(event["body"]) if isinstance(event.get("body"), str) else event


def tool_result(result: dict) -> dict:
    return {"statusCode": 200, "body": json.dumps(result)}


def has_account(account_number) -> bool:
    return bool(account_number) and account_number != NO_VALUE


def chargers_of(account_number: str) -> list:
    return table.query(
        KeyConditionExpression="AccountNumber = :account",
        ExpressionAttributeValues={":account": account_number},
    )["Items"]


def find_charger(account_number: str, charger_id: str):
    return table.get_item(Key={"AccountNumber": account_number, "ChargerId": charger_id}).get("Item")
