"""
Writes down how a call ended, on the customer profile of the caller.

A contact flow invokes this Lambda when its AI agent gives the call back for
good: with the tool that ends the call, or with the one that passes the
caller to a person. Both tools take one input, the reason, in which the
agent says what the call was about and what was done. The flow passes it on
as ``summary``, and this function keeps it in one attribute of the caller's
customer profile, with the date and the experience that took the call:

    2026-12-19 Orders: The customer ordered two pizzas for tonight.
    2026-12-19 Orders, passed to a person: The customer wants a refund.

The flow of the caller's next call reads that attribute with the profile, and
gives it to its agent as a session variable. That is all the memory there is:
the last call, in one sentence.

A profile attribute holds 255 characters: a longer entry is cut.

The call ends the same whether this works or not: the function answers with
what happened and never fails.

Parameters of the "Invoke AWS Lambda function" block
----------------------------------------------------
summary           the reason the agent gave ($.Lex.SessionAttributes.reason)
experience        the name of the experience that took the call
ended_with        the tool the agent used
profile_id        the profile the flow found for the caller ($.Customer.ProfileId)
customer_address  the caller's number, to find the profile when the flow has none
attribute         the profile attribute to write (default: LastContact)
escalated_with    the name of the tool that passes a caller to a person

Environment variables
---------------------
DOMAIN_NAME       the Customer Profiles domain of the instance
"""

import datetime
import logging
import os
import re

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

profiles = boto3.client("customer-profiles")

DOMAIN_NAME = os.environ["DOMAIN_NAME"]
DEFAULT_ATTRIBUTE = "LastContact"

# What a profile attribute holds at most.
LONGEST = 255

_PROFILE_ID = re.compile(r"^[a-f0-9]{32}$")


def _value(raw) -> str:
    """What the flow passed for a parameter. A reference the flow could not
    resolve arrives empty, or as the reference itself."""
    text = "" if raw is None else str(raw).strip()

    return "" if text.startswith("$.") else text


def entry(today: datetime.date, experience: str, passed_on: bool, summary: str) -> str:
    """What is kept of a call, in at most ``LONGEST`` characters."""
    text = f"{today.isoformat()} {experience}{', passed to a person' if passed_on else ''}: {' '.join(summary.split())}"

    return text if len(text) <= LONGEST else text[:LONGEST - 1] + "…"


def profile_of(profile_id: str, customer_address: str):
    """The profile to write on: the one the flow found, or the one profile
    that has the caller's number. None when there is none, or several."""
    if _PROFILE_ID.match(profile_id):
        return profile_id

    if not customer_address:
        return None

    found = profiles.search_profiles(DomainName=DOMAIN_NAME, KeyName="_phone", Values=[customer_address]).get("Items", [])

    return found[0]["ProfileId"] if len(found) == 1 else None


def handler(event, context):
    parameters = (event.get("Details") or {}).get("Parameters") or {}
    summary = _value(parameters.get("summary"))

    if not summary:
        return {"remembered": "false", "why": "the agent gave no reason"}

    try:
        profile_id = profile_of(_value(parameters.get("profile_id")), _value(parameters.get("customer_address")))

        if not profile_id:
            return {"remembered": "false", "why": "the caller has no customer profile, or more than one"}

        ended_with, escalated_with = _value(parameters.get("ended_with")), _value(parameters.get("escalated_with"))
        kept = entry(
            datetime.datetime.now(datetime.timezone.utc).date(),
            _value(parameters.get("experience")) or "?",
            bool(escalated_with) and ended_with == escalated_with,
            summary,
        )
        profiles.update_profile(
            DomainName=DOMAIN_NAME, ProfileId=profile_id,
            Attributes={_value(parameters.get("attribute")) or DEFAULT_ATTRIBUTE: kept},
        )

        return {"remembered": "true"}
    except Exception as error:      # the call ends the same
        logger.exception("The call could not be written down")

        return {"remembered": "false", "why": str(error)[:200]}
