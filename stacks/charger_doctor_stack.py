"""Charger doctor: diagnoses the caller's charger and fixes what it can.

An agent with the support articles and two tools of its own: one reads the
caller's charger, the other restarts it once the caller agrees. The chargers
are simulated (see ``assets/charger_doctor/tools/common.py``).

Try it with the outbound caller of the shared stack:
{"customer_phone": "+34600000000", "experience": "ChargerDoctor"}
"""

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_bedrockagentcore as agentcore,
    aws_dynamodb as dynamodb,
    aws_lambda as _lambda,
)
from constructs import Construct

from connect_pattern import ConnectPatternProps, Experience
from connect_pattern.prompts import voice_agent_prompt

from .common import AGENT_MODEL_ID, ASSETS_PATH, LAMBDA_ARCHITECTURE, LAMBDA_RUNTIME, TIME_ZONE, read_json
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "charger_doctor"


class ChargerDoctorStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, shared: SharedStack, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        self._chargers = dynamodb.Table(
            self, "ChargersTable",
            partition_key=dynamodb.Attribute(name="CustomerAddress", type=dynamodb.AttributeType.STRING),
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.experience = Experience(
            self, "ChargerDoctor",
            pattern=shared.connect_pattern,
            # The prompt builder adds what every voice agent needs around the
            # role and the instructions: tools, variables, message format, language.
            prompt=voice_agent_prompt(
                role=(CONTENT_PATH / "role.txt").read_text(),
                instructions=(CONTENT_PATH / "instructions.txt").read_text(),
                knowledge_base_language="English",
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
            schema=agentcore.ToolSchema.from_local_asset(str(CONTENT_PATH / schema_file)),
        )
