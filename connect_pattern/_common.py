"""Constants shared by the modules that make up ``ConnectPattern``."""

from pathlib import Path

from aws_cdk import aws_lambda as _lambda

# Lambda handlers shipped with the construct.
ASSETS_PATH = Path(__file__).parent / "assets"

LAMBDA_RUNTIME = _lambda.Runtime.PYTHON_3_14
