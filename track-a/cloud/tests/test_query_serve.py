"""The Query API as `telehealth-cloud serve --role query` starts it: one rule decides which address a request counts under."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator

import httpx
import pytest

FAILURES = 3


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def query_url(database_url: str, control_database_url: str) -> Iterator[str]:
    port = free_port()
    env = {
        **os.environ,
        "TELEHEALTH_QUERY_AUTH_FAILURES": str(FAILURES),
        "TELEHEALTH_TRUSTED_PROXY_HOPS": "0",  # no proxy in front: the socket peer is the only source there is
    }
    server = subprocess.Popen(
        [sys.executable, "-m", "telehealth_cloud.cli", "--database-url", database_url, "--control-database-url",
         control_database_url, "serve", "--role", "query", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if server.poll() is not None or time.monotonic() > deadline:
                pytest.fail("the query service did not start")
            time.sleep(0.2)
        yield url
    finally:
        server.terminate()
        server.wait(timeout=10)


def test_a_client_cannot_pick_the_address_it_is_counted_under(query_url: str):
    """From loopback, uvicorn's proxy-headers middleware would take the client address from X-Forwarded-For, so a client
    could change address on every request and never run out of failed attempts."""
    statuses = [
        httpx.get(f"{query_url}/api/metrics", headers={"Authorization": "Bearer wrong", "X-Forwarded-For": f"203.0.113.{n}"}).status_code
        for n in range(FAILURES + 2)
    ]
    assert statuses[:FAILURES] == [401] * FAILURES
    assert statuses[FAILURES:] == [429, 429]
