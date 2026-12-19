"""MCP tool GET_CHARGER_STATUS: the chargers of the customer's account, with
what each one reports right now."""

from common import chargers_of, has_account, tool_input, tool_result


def handler(event, context):
    try:
        account_number = tool_input(event).get("account_number")

        if not has_account(account_number):
            return tool_result({
                "status": "NO_ACCOUNT",
                "reason": "The number the customer is calling from has no account.",
            })

        chargers = chargers_of(account_number)

        if not chargers:
            return tool_result({"status": "NO_CHARGERS", "reason": "The account has no charger."})

        return tool_result({
            "status": "FOUND",
            "chargers": [
                {
                    "charger_id": charger["ChargerId"],
                    "name": charger["name"],
                    "model": charger["model"],
                    "state": charger["state"],
                    "error_code": charger.get("error_code", "NONE"),
                    "firmware_version": charger["firmware_version"],
                    "last_seen": charger["last_seen"],
                }
                for charger in chargers
            ],
        })
    except Exception as e:
        return tool_result({"status": "LOOKUP_ERROR", "reason": str(e)})
