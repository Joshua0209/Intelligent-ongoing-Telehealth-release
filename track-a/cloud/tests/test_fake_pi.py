"""The fake Pi against a server that cuts its response off, which no real database is needed for."""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from telehealth_cloud.fake_pi import DeliveryError, deliver

BODY = b'{"frozen":"bytes"}'
DIGEST = hashlib.sha256(BODY).hexdigest()


class CutOffServer(ThreadingHTTPServer):
    """Answers each request with the next scripted reply; a reply is (status, headers, wire body, declared length)."""

    def __init__(self, replies: list[tuple[int, dict[str, str], bytes, int]]) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers["Content-Length"]))
                status, headers, wire, declared = replies[min(len(self.server.received), len(replies) - 1)]
                self.server.received.append(status)
                self.send_response(status)
                self.send_header("Content-Length", str(declared))
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(wire)
                self.close_connection = True  # a short body then ends the stream, as a dropped link would

            def log_message(self, *args: object) -> None:
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.received: list[int] = []


def receipt() -> bytes:
    return json.dumps({"status": "accepted", "batch_digest": DIGEST}).encode()


@pytest.fixture
def serve():
    servers: list[CutOffServer] = []

    def start(replies: list[tuple[int, dict[str, str], bytes, int]]) -> tuple[str, CutOffServer]:
        server = CutOffServer(replies)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{server.server_address[1]}", server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_a_receipt_cut_off_mid_body_is_resent_until_a_whole_one_arrives(serve):
    whole = receipt()
    url, server = serve([(200, {}, whole[:10], len(whole)), (200, {}, whole, len(whole))])

    reply = deliver(url, BODY, sleep=lambda _: None)

    assert (reply.status, len(server.received)) == (200, 2)


def test_a_503_whose_body_is_cut_off_is_still_retried(serve):
    whole = receipt()
    url, server = serve([(503, {"Retry-After": "1"}, b'{"stat', 40), (200, {}, whole, len(whole))])
    waits: list[float] = []

    reply = deliver(url, BODY, sleep=waits.append, jitter=lambda: 0.0)

    assert (reply.status, len(server.received), waits) == (200, 2, [1.0])


def test_a_409_whose_body_is_cut_off_is_quarantined_not_retried(serve):
    url, server = serve([(409, {}, b'{"stat', 40)])

    with pytest.raises(DeliveryError) as caught:
        deliver(url, BODY, sleep=lambda _: pytest.fail("retried a 409"))

    assert (caught.value.response.status, len(server.received)) == (409, 1)
