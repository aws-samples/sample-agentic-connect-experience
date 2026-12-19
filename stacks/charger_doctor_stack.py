"""Charger doctor: diagnoses the caller's chargers and fixes what it can.

An agent with the support articles and two tools of its own: one reads the
chargers of the caller's account, the other restarts one of them once the
caller agrees. The account is the one on the customer profile of the number
the caller is calling from, which the flow looks up. The chargers are
simulated (see ``assets/charger_doctor/tools/common.py``).

Try it with the outbound caller of the shared stack:
{"customer_phone": "+34600000000", "experience": "ChargerDoctor"}
"""

from aws_cdk import (
    Duration,
    Stack,
    aws_lambda as _lambda,
)
from constructs import Construct

from connect_pattern import ConnectPatternProps, Experience
from connect_pattern.prompts import voice_agent_prompt

from .common import (
    AGENT_MODEL_ID,
    ASSETS_PATH,
    LAMBDA_ARCHITECTURE,
    LAMBDA_RUNTIME,
    SESSION_DATA,
    SESSION_VARIABLES,
    TIME_ZONE,
    read_json,
)
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "charger_doctor"


class ChargerDoctorStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, shared: SharedStack, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        self._chargers = shared.chargers

        self.experience = Experience(
            self, "ChargerDoctor",
            pattern=shared.connect_pattern,
            # The prompt builder adds what every voice agent needs around the
            # role and the instructions: tools, variables, message format, language.
            prompt=voice_agent_prompt(
                role=(CONTENT_PATH / "role.txt").read_text(),
                instructions=(CONTENT_PATH / "instructions.txt").read_text(),
                knowledge_base_language="English",
                # Who the agent says it is when another agent hands it a caller.
                introduction=(CONTENT_PATH / "introduction.txt").read_text(),
                session_variables=SESSION_VARIABLES,
            ),
            model_id=AGENT_MODEL_ID,
            knowledge_base=shared.support_articles,
            tools=[
                self._tool("GET_CHARGER_STATUS", "FuncGetChargerStatus", "get_status.handler",
                           "get_charger_status_tool_schema.json"),
                self._tool("REBOOT_CHARGER", "FuncRebootCharger", "reboot.handler",
                           "reboot_charger_tool_schema.json"),
            ],
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
            session_data=SESSION_DATA,
        )

    def _tool(self, name: str, construct_id: str, handler: str, schema_file: str) -> ConnectPatternProps.McpTool:
        function = _lambda.Function(
            self, construct_id,
            runtime=LAMBDA_RUNTIME,
            architecture=LAMBDA_ARCHITECTURE,
            timeout=Duration.seconds(30),
            code=_lambda.Code.from_asset(str(CONTENT_PATH / "tools")),
            handler=handler,
            environment={
                "TABLE_NAME": self._chargers.table_name,
            },
        )

        self._chargers.grant_read_write_data(function)

        return ConnectPatternProps.McpTool(
            name=name,
            function=function,
            schema=CONTENT_PATH / schema_file,
        )
