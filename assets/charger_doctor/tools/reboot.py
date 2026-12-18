"""MCP tool REBOOT_CHARGER: restarts the customer's charger remotely.

The reboot is simulated: it clears the error and sets the charger to READY.

The tool answers that the restart has started, not how it ended. What the
charger reports afterwards is for GET_CHARGER_STATUS to say, so that the
agent reads it before telling the customer the charger is ready. An answer
that already said READY made the agent skip that check.
"""

from common import find_charger, now, table, tool_input, tool_result


def handler(event, context):
    try:
        arguments = tool_input(event)
        customer_address = arguments["customer_address"]

        # The model must not restart a charger the customer did not agree to restart.
        if arguments.get("confirmed") is not True:
            return tool_result({
                "status": "NOT_CONFIRMED",
                "reason": "Ask the customer to confirm the restart, then call the tool with confirmed set to true.",
            })

        if not find_charger(customer_address):
            return tool_result({
                "status": "CHARGER_NOT_FOUND",
                "reason": "Call GET_CHARGER_STATUS first.",
            })

        table.update_item(
            Key={"CustomerAddress": customer_address},
            UpdateExpression="SET #state = :ready, last_reboot = :now, last_seen = :now REMOVE error_code",
            ExpressionAttributeNames={"#state": "state"},
            ExpressionAttributeValues={":ready": "READY", ":now": now()},
        )

        return tool_result({"status": "REBOOTED", "state": "RESTARTING"})
    except Exception as e:
        return tool_result({"status": "REBOOT_ERROR", "reason": str(e)})
