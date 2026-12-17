"""MCP tool GET_CHARGER_STATUS: the live state of the customer's charger."""

from common import find_charger, register_demo_charger, tool_input, tool_result


def handler(event, context):
    try:
        customer_address = tool_input(event)["customer_address"]
        charger = find_charger(customer_address) or register_demo_charger(customer_address)

        return tool_result({
            "status": "FOUND",
            "charger_id": charger["charger_id"],
            "model": charger["model"],
            "state": charger["state"],
            "error_code": charger.get("error_code", "NONE"),
            "firmware_version": charger["firmware_version"],
            "last_seen": charger["last_seen"],
        })
    except Exception as e:
        return tool_result({"status": "LOOKUP_ERROR", "reason": str(e)})
