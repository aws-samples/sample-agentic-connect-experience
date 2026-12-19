"""The CDK app as it is deployed: `python app.py`, read back from its output."""

import json
import os
import subprocess
import sys

import pytest

from conftest import REPO_ROOT

STACKS = [
    "AgenticConnectStack", "CustomerSupportStack", "TechnicianVisitStack", "ChargerDoctorStack", "FrontDoorStack",
    "SignUpStack",
]


@pytest.fixture(scope="module")
def stacks(tmp_path_factory) -> dict:
    """The stacks of the app, as described in the manifest it synthesizes."""
    out = tmp_path_factory.mktemp("cdk.out")
    environment = {**os.environ, "CDK_OUTDIR": str(out), "CDK_DEFAULT_ACCOUNT": "111122223333"}
    subprocess.run([sys.executable, "app.py"], cwd=REPO_ROOT, env=environment, check=True, capture_output=True)

    artifacts = json.loads((out / "manifest.json").read_text())["artifacts"]

    return {
        name: artifact["properties"]
        for name, artifact in artifacts.items()
        if artifact["type"] == "aws:cloudformation:stack"
    }


def test_the_app_has_a_shared_stack_and_one_stack_per_experience(stacks):
    assert sorted(stacks) == sorted(STACKS)


def test_every_stack_has_termination_protection_off(stacks):
    assert {name: stack.get("terminationProtection") for name, stack in stacks.items()} == dict.fromkeys(STACKS, False)


def test_every_stack_carries_the_auto_delete_tag(stacks):
    assert {name: stack.get("tags") for name, stack in stacks.items()} == dict.fromkeys(STACKS, {"auto-delete": "false"})
