"""Settings shared by the stacks of the sample."""

import json
from pathlib import Path

from aws_cdk import aws_lambda as _lambda

# One folder of content per experience: prompt, language rows, tools, documents.
ASSETS_PATH = Path(__file__).parent.parent / "assets"

AGENT_MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
TIME_ZONE = "Europe/Madrid"

LAMBDA_RUNTIME = _lambda.Runtime.PYTHON_3_14
LAMBDA_ARCHITECTURE = _lambda.Architecture.ARM_64


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())
