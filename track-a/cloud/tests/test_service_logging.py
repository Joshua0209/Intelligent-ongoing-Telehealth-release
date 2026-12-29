"""The HTTP services must emit their own INFO logs: the rejection reason is how an operator tells which Pis are misbehaving."""

from __future__ import annotations

import subprocess
import sys

import pytest

# A fresh interpreter: under pytest the root logger already has a capture handler, which makes `basicConfig` a no-op.
SCRIPT = """
import logging
from unittest import mock
from telehealth_cloud import cli

with mock.patch.object(cli.uvicorn, "run"), mock.patch.object(cli, "{factory}", return_value=None):
    cli.main(["serve", "--role", "{role}"])
print(logging.getLogger("telehealth_cloud.{role}").isEnabledFor(logging.INFO))
"""


@pytest.mark.parametrize(
    ("role", "factory"),
    [("ingest", "create_app"), ("device", "create_device_app"), ("provisioning", "create_provisioning_app"), ("query", "create_query_app")],
)
def test_serve_emits_the_services_info_logs(role: str, factory: str):
    result = subprocess.run([sys.executable, "-c", SCRIPT.format(role=role, factory=factory)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "True"
