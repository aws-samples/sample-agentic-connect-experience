"""Technician visit: records when a technician can come, through one tool.

It is an outbound experience. Start it with the outbound caller of the shared
stack: {"customer_phone": "+34600000000", "experience": "TechnicianVisit"}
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

from .common import AGENT_MODEL_ID, ASSETS_PATH, LAMBDA_ARCHITECTURE, LAMBDA_RUNTIME, TIME_ZONE, read_json
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "technician_visit"


class TechnicianVisitStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, shared: SharedStack, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        visits = dynamodb.Table(
            self, "TechnicianVisitsTable",
            partition_key=dynamodb.Attribute(name="CustomerAddress", type=dynamodb.AttributeType.STRING),
            removal_policy=RemovalPolicy.DESTROY,
        )

        update_visit = _lambda.Function(
            self, "FuncUpdateTechnicianVisit",
            runtime=LAMBDA_RUNTIME,
            architecture=LAMBDA_ARCHITECTURE,
            timeout=Duration.seconds(30),
            code=_lambda.Code.from_asset(str(CONTENT_PATH / "tool")),
            handler="index.handler",
            environment={
                "TABLE_NAME": visits.table_name,
            },
        )

        visits.grant_write_data(update_visit)

        self.experience = Experience(
            self, "TechnicianVisit",
            pattern=shared.connect_pattern,
            prompt=(CONTENT_PATH / "prompt.yaml").read_text(),
            model_id=AGENT_MODEL_ID,
            tools=[
                ConnectPatternProps.McpTool(
                    name="UPDATE_TECHNICIAN_VISIT",
                    function=update_visit,
                    schema=agentcore.ToolSchema.from_local_asset(str(CONTENT_PATH / "tool_schema.json")),
                )
            ],
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
        )
