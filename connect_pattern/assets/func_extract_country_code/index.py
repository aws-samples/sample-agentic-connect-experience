import os
import re

# Used when the flow does not pass its own fallback (see handler).
FALLBACK_COUNTRY_CODE = os.environ.get('FALLBACK_COUNTRY_CODE', '+1')

# A phone number in E.164 format: a plus sign and 7 to 15 digits.
_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def handler(event, context):
    """
    Find which of an experience's country codes the customer's phone number
    starts with.

    Wire this Lambda into a contact flow via an "Invoke AWS Lambda function"
    block. Return values are exposed to the flow as $.External.<key>.

    The flow says which country codes it has a language row for, and which one
    to answer with when the customer's is not among them, as parameters of the
    block:

      supported_country_codes: "+1,+34"
      fallback_country_code:   "+1"

    Output:
      {
        "country_code": "+34"
      }
    """
    details = event.get("Details") or {}
    parameters = details.get("Parameters") or {}

    supported = _split(parameters.get("supported_country_codes"))
    fallback = {"country_code": parameters.get("fallback_country_code") or FALLBACK_COUNTRY_CODE}

    # CustomerEndpoint is null (not absent) on contacts that have no phone
    # number, such as chats, so every level is read defensively.
    contact_data = details.get("ContactData") or {}
    address = (contact_data.get("CustomerEndpoint") or {}).get("Address") or ""
    number = re.sub(r"[\s().-]", "", address)

    if not _E164.match(number):
        return fallback

    # Longest code first, so that "+1242" wins over "+1" when both have a row.
    for code in sorted(supported, key=len, reverse=True):
        if number.startswith(code):
            return {"country_code": code}

    return fallback


def _split(codes):
    return [code.strip() for code in (codes or "").split(",") if code.strip()]
