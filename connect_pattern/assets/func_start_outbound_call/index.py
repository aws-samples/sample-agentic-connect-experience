"""Places an outbound call that runs an experience.

Invoke with the customer's number in E.164 format and the name of the
experience (the name of its contact flow):

    {"customer_phone": "+34600000000", "experience": "Support"}
"""

import json
import logging
import os

import boto3

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

INSTANCE_ID = os.environ.get("INSTANCE_ID")
SOURCE_PHONE = os.environ.get("SOURCE_PHONE")

connect = boto3.client("connect")


def _response(status_code, body):
    return {
        "statusCode": status_code,
        "body": json.dumps(body),
    }


def _contact_flows():
    """Name -> ID of the contact flows of the instance."""
    flows = {}

    for page in connect.get_paginator("list_contact_flows").paginate(
            InstanceId=INSTANCE_ID, ContactFlowTypes=["CONTACT_FLOW"]):
        for flow in page["ContactFlowSummaryList"]:
            flows[flow["Name"]] = flow["Id"]

    return flows


def handler(event, context):
    customer_phone = (event.get("customer_phone") or "").strip()
    experience = (event.get("experience") or "").strip()

    if not customer_phone:
        return _response(400, "customer_phone is required, in E.164 format (for example +34600000000)")

    if not experience:
        return _response(400, "experience is required: the name of the experience to run")

    try:
        flows = _contact_flows()

        if experience not in flows:
            return _response(404, f"There is no experience called '{experience}'")

        connect.start_outbound_voice_contact(
            DestinationPhoneNumber=customer_phone,
            ContactFlowId=flows[experience],
            InstanceId=INSTANCE_ID,
            SourcePhoneNumber=SOURCE_PHONE,
            TrafficType="CAMPAIGN",
        )
    except Exception as e:
        logger.exception("The outbound call could not be placed")
        return _response(500, str(e))

    return _response(200, "Flow started successfully")
