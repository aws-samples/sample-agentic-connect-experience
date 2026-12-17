import importlib.util
import os
import sys
from pathlib import Path

import aws_cdk as cdk
import pytest

REPO_ROOT = Path(__file__).parent.parent

# The Lambda handlers create their boto3 clients when they are imported.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

ENV = cdk.Environment(account="111122223333", region="us-east-1")


@pytest.fixture
def app() -> cdk.App:
    """Nothing in the constructs needs Docker to synthesize."""
    return cdk.App()


def load_handler(relative_path: str):
    """Import a Lambda handler file as its own module (they are all called
    ``index.py``, so they cannot be imported by name)."""
    path = REPO_ROOT / relative_path
    name = "handler_" + "_".join(path.with_suffix("").parts[-2:])
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)

    # Handlers import the modules that sit next to them, as they do in Lambda.
    sys.path.insert(0, str(path.parent))

    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))

    return module
