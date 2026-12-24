"""Shared pytest fixtures for the AgentTape test-suite."""

from __future__ import annotations

import gzip
import json
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


@pytest.fixture
def cassette_dir(tmp_path: Path) -> Path:
    d = tmp_path / "cassettes"
    d.mkdir()
    return d


class LocalServer:
    """A real HTTP server on loopback, so adapters are tested against real sockets.

    ``hits`` lists every request that actually reached it — the proof, in replay
    tests, that nothing touched the network.
    """

    def __init__(self, server: ThreadingHTTPServer) -> None:
        self._server = server
        self.host = "127.0.0.1"
        self.port: int = server.server_address[1]
        self.url = f"http://{self.host}:{self.port}"
        self.hits: list[str] = []


def _make_handler(state: LocalServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:  # keep test output quiet
            pass

        def _send(self, status: int, body: bytes, headers: list[tuple[str, str]]) -> None:
            self.send_response(status)
            for key, value in headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _handle(self) -> None:
            state.hits.append(f"{self.command} {self.path}")
            length = int(self.headers.get("Content-Length") or 0)
            sent = self.rfile.read(length) if length else b""
            path = self.path.split("?")[0]
            as_json = [("Content-Type", "application/json")]
            if path == "/json":
                reply = {
                    "method": self.command,
                    "path": self.path,
                    "body_len": len(sent),
                    "content_type": self.headers.get("Content-Type"),
                }
                self._send(200, json.dumps(reply).encode(), as_json)
            elif path == "/redirect":
                self._send(302, b"", [("Location", "/json?after=redirect")])
            elif path == "/gzip":
                body = gzip.compress(b'{"zipped": true}')
                self._send(200, body, [*as_json, ("Content-Encoding", "gzip")])
            elif path == "/cookies":
                cookies = [("Set-Cookie", "a=1; Path=/"), ("Set-Cookie", "b=2; Path=/")]
                self._send(200, b"{}", [*as_json, *cookies])
            elif path == "/boom":
                self._send(500, b'{"error": "boom"}', as_json)
            elif path == "/sse":
                self._send(
                    200, b"data: one\n\ndata: two\n\n", [("Content-Type", "text/event-stream")]
                )
            elif path == "/bin":
                self._send(200, bytes(range(256)), [("Content-Type", "application/octet-stream")])
            else:
                self._send(404, b"not found", [("Content-Type", "text/plain")])

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _handle

    return Handler


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        # Tests open a socket and close it without speaking HTTP; the reset that
        # follows is expected, so do not print a traceback for it.
        pass


@pytest.fixture
def http_server() -> Iterator[LocalServer]:
    server = _QuietServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    state = LocalServer(server)
    server.RequestHandlerClass = _make_handler(state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def chat_response_factory() -> Callable[..., dict[str, Any]]:
    def make(content: str = "hello world", model: str = "gpt-4o-mini") -> dict[str, Any]:
        return {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    return make


@pytest.fixture
def openai_client_factory(chat_response_factory: Callable[..., dict[str, Any]]) -> Any:
    """Return (factory, counter) where factory() builds an offline OpenAI client."""

    pytest.importorskip("openai")
    pytest.importorskip("httpx")
    import httpx
    from openai import OpenAI

    counter = {"calls": 0}

    def factory(content: str = "hello world", model: str = "gpt-4o-mini") -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            counter["calls"] += 1
            return httpx.Response(200, json=chat_response_factory(content, model))

        return OpenAI(
            api_key="sk-test-secret-abcdefghijklmnopqrstuvwxyz",
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    return factory, counter
