"""The raw-HTTP adapters for aiohttp, urllib3 and httpx2.

Every test drives the real client library against a real loopback server, records
once, then replays and asserts the server saw nothing — the "zero network in
replay" guarantee, checked at the socket rather than with a mocked transport.
"""

from __future__ import annotations

import asyncio
import json
import warnings
from pathlib import Path
from typing import Any

import pytest

import agenttape.cassette as cio
from agenttape import tool, use_cassette
from agenttape.config import Config
from agenttape.errors import (
    StreamingNotRecordedWarning,
    StreamingReplayError,
    UnmatchedInteractionError,
)
from agenttape.redaction import RedactionConfig


def _empty_cassette(cassette_dir: Path, name: str) -> None:
    (cassette_dir / f"{name}.yaml").write_text("version: '1'\ninteractions: []\n", encoding="utf-8")


def _no_redaction(cassette_dir: Path) -> Config:
    # Set-Cookie is redacted by default; switch that off to assert cookie round-trips.
    return Config(cassette_dir=cassette_dir, redact=RedactionConfig(enabled=False))


# --------------------------------------------------------------------------- #
# aiohttp
# --------------------------------------------------------------------------- #


def test_aiohttp_record_replay_no_network(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> dict[str, Any]:
        out: dict[str, Any] = {}
        async with aiohttp.ClientSession(headers={"X-App": "demo"}) as s:
            async with s.get(f"{http_server.url}/json", params={"q": "1"}) as r:
                out["get"] = (r.status, await r.json())
            async with s.post(f"{http_server.url}/json", json={"a": 1}) as r:
                out["json"] = await r.json()
            async with s.post(f"{http_server.url}/json", data={"k": "v", "n": 2}) as r:
                out["form"] = await r.json()
            async with s.post(f"{http_server.url}/json", data=b"raw-bytes") as r:
                out["raw"] = await r.text()
            async with s.get(f"{http_server.url}/gzip") as r:
                out["gzip"] = await r.json()
            async with s.get(f"{http_server.url}/bin") as r:
                out["bin"] = await r.read()
        return out

    with use_cassette("aio", mode="record", cassette_dir=cassette_dir):
        recorded = asyncio.run(agent())
    assert recorded["get"][0] == 200
    assert recorded["get"][1]["path"] == "/json?q=1"  # params merged into the URL
    assert recorded["json"]["content_type"] == "application/json"
    assert recorded["form"]["content_type"] == "application/x-www-form-urlencoded"
    assert recorded["gzip"] == {"zipped": True}
    assert recorded["bin"] == bytes(range(256))

    cassette = cio.read_cassette(cassette_dir / "aio.yaml")
    assert [i.kind for i in cassette.interactions] == ["http"] * 6
    assert cassette.interactions[0].boundary == http_server.url
    # Bodies are captured structurally, like the other raw-HTTP adapters.
    assert cassette.interactions[1].request["json"] == {"a": 1}
    assert cassette.interactions[2].request["form"] == {"k": "v", "n": "2"}
    assert cassette.interactions[3].request["text"] == "raw-bytes"
    # The decoded body is recorded, so the wire-encoding header must be gone.
    assert "Content-Encoding" not in cassette.interactions[4].response["headers"]

    hits = len(http_server.hits)
    with use_cassette("aio", mode="none", cassette_dir=cassette_dir):
        replayed = asyncio.run(agent())
    assert replayed == recorded
    assert len(http_server.hits) == hits  # zero network in replay


def test_aiohttp_secrets_never_reach_the_cassette(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> None:
        headers = {"Authorization": "Bearer sk-test-secret-abcdefghijklmnopqrstuvwxyz"}
        async with aiohttp.ClientSession(headers=headers) as s:
            await s.post(f"{http_server.url}/json", json={"user": "ada", "password": "hunter2"})

    with use_cassette("sec", mode="record", cassette_dir=cassette_dir):
        asyncio.run(agent())
    text = (cassette_dir / "sec.yaml").read_text(encoding="utf-8")
    assert "sk-test-secret" not in text
    assert "hunter2" not in text
    # A redacted body still matches: the key was computed before redaction.
    hits = len(http_server.hits)
    with use_cassette("sec", mode="none", cassette_dir=cassette_dir):
        asyncio.run(agent())
    assert len(http_server.hits) == hits


def test_aiohttp_unrecorded_request_fails_closed(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _empty_cassette(cassette_dir, "empty")

    async def agent() -> None:
        async with aiohttp.ClientSession() as s:
            await s.get(f"{http_server.url}/json")

    with (
        use_cassette("empty", mode="none", cassette_dir=cassette_dir),
        pytest.raises(UnmatchedInteractionError) as excinfo,
    ):
        asyncio.run(agent())
    assert http_server.hits == []  # raised instead of reaching the network
    assert "ignore_hosts" in str(excinfo.value)


def test_aiohttp_redirect_keeps_final_url_and_history(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> tuple[str, list[int], str]:
        async with aiohttp.ClientSession() as s, s.get(f"{http_server.url}/redirect") as r:
            return str(r.url), [h.status for h in r.history], (await r.json())["path"]

    with use_cassette("redir", mode="record", cassette_dir=cassette_dir):
        recorded = asyncio.run(agent())
    assert recorded == (f"{http_server.url}/json?after=redirect", [302], "/json?after=redirect")
    cassette = cio.read_cassette(cassette_dir / "redir.yaml")
    assert len(cassette.interactions) == 1  # the whole redirect chain is one interaction
    with use_cassette("redir", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == recorded


def test_aiohttp_raise_for_status_raises_a_real_error_on_replay(
    http_server: Any, cassette_dir: Path
) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> tuple[Any, ...]:
        out: list[Any] = []
        async with aiohttp.ClientSession(raise_for_status=True) as s:
            try:
                await s.get(f"{http_server.url}/boom")
            except aiohttp.ClientResponseError as exc:
                out += [type(exc).__name__, exc.status, exc.message]
        async with aiohttp.ClientSession() as s, s.get(f"{http_server.url}/boom") as r:
            out += [r.status, r.ok]
            try:
                r.raise_for_status()
            except aiohttp.ClientResponseError as exc:
                out.append(exc.status)
        return tuple(out)

    expected = ("ClientResponseError", 500, "Internal Server Error", 500, False, 500)
    with use_cassette("rfs", mode="record", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == expected
    cassette = cio.read_cassette(cassette_dir / "rfs.yaml")
    # Recorded as a 500 *response*, not as an exception.
    assert [i.response["status_code"] for i in cassette.interactions] == [500, 500]
    hits = len(http_server.hits)
    with use_cassette("rfs", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == expected
    assert len(http_server.hits) == hits


def test_aiohttp_streamed_reads_and_cookies_survive_replay(
    http_server: Any, cassette_dir: Path
) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> tuple[int, list[str], list[str]]:
        jar = aiohttp.CookieJar(unsafe=True)  # accept cookies from an IP host
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            async with s.get(f"{http_server.url}/json") as r:
                size = sum([len(chunk) async for chunk in r.content.iter_chunked(8)])
            async with s.get(f"{http_server.url}/cookies") as r:
                cookies = sorted(r.cookies.keys())
            return size, cookies, sorted(c.key for c in jar)

    config = _no_redaction(cassette_dir)
    with use_cassette("cookies", mode="record", config=config):
        recorded = asyncio.run(agent())
    assert recorded[0] > 0
    assert recorded[1:] == (["a", "b"], ["a", "b"])
    with use_cassette("cookies", mode="none", config=config):
        assert asyncio.run(agent()) == recorded


def test_aiohttp_multipart_upload_matches_on_replay(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> int:
        form = aiohttp.FormData()
        form.add_field("note", "hello")
        form.add_field(
            "file", b"\x00\x01binary", filename="a.bin", content_type="application/x-bin"
        )
        async with aiohttp.ClientSession() as s, s.post(f"{http_server.url}/json", data=form) as r:
            return int((await r.json())["body_len"])

    with use_cassette("mp", mode="record", cassette_dir=cassette_dir):
        recorded = asyncio.run(agent())
    parts = cio.read_cassette(cassette_dir / "mp.yaml").interactions[0].request["multipart"]
    assert [p["name"] for p in parts] == ["note", "file"]
    assert parts[0]["value"] == "hello"
    assert parts[1]["filename"] == "a.bin" and parts[1]["size"] == 8 and "sha256" in parts[1]
    hits = len(http_server.hits)
    with use_cassette("mp", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == recorded
    assert len(http_server.hits) == hits


def test_aiohttp_base_url_session(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> str:
        async with aiohttp.ClientSession(base_url=http_server.url) as s, s.get("/json") as r:
            return str((await r.json())["path"])

    with use_cassette("base", mode="record", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == "/json"
    request = cio.read_cassette(cassette_dir / "base.yaml").interactions[0].request
    assert request["url"] == f"{http_server.url}/json"
    with use_cassette("base", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == "/json"


def test_aiohttp_event_stream_runs_live_and_is_not_recorded(
    http_server: Any, cassette_dir: Path
) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> str:
        async with aiohttp.ClientSession() as s, s.get(f"{http_server.url}/sse") as r:
            return str(await r.text())

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with use_cassette("sse", mode="record", cassette_dir=cassette_dir):
            assert asyncio.run(agent()) == "data: one\n\ndata: two\n\n"
    assert any(issubclass(w.category, StreamingNotRecordedWarning) for w in caught)
    assert cio.read_cassette(cassette_dir / "sse.yaml").interactions == []
    # Nothing was recorded, so replay fails closed rather than streaming for real.
    hits = len(http_server.hits)
    with (
        use_cassette("sse", mode="none", cassette_dir=cassette_dir),
        pytest.raises(UnmatchedInteractionError),
    ):
        asyncio.run(agent())
    assert len(http_server.hits) == hits


def test_aiohttp_websocket_in_replay_raises(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _empty_cassette(cassette_dir, "ws")

    async def agent() -> None:
        async with aiohttp.ClientSession() as s:
            await s.ws_connect(f"{http_server.url}/ws")

    with (
        use_cassette("ws", mode="none", cassette_dir=cassette_dir),
        pytest.raises(StreamingReplayError),
    ):
        asyncio.run(agent())
    assert http_server.hits == []


def test_aiohttp_inside_a_tool_records_only_the_tool(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    @tool
    async def lookup(q: str) -> dict[str, Any]:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{http_server.url}/json", params={"q": q}) as r:
                return dict(await r.json())

    with use_cassette("nest", mode="record", cassette_dir=cassette_dir):
        recorded = asyncio.run(lookup("x"))
    cassette = cio.read_cassette(cassette_dir / "nest.yaml")
    assert [i.kind for i in cassette.interactions] == ["tool"]  # outermost boundary wins
    hits = len(http_server.hits)
    with use_cassette("nest", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(lookup("x")) == recorded
    assert len(http_server.hits) == hits


def test_aiohttp_request_body_shapes(http_server: Any, cassette_dir: Path) -> None:
    """Text, repeated form pairs, payload objects and unreadable streams."""

    aiohttp = pytest.importorskip("aiohttp")
    import io

    async def agent() -> list[int]:
        form = aiohttp.FormData()
        form.add_field("doc", io.BytesIO(b"file-bytes"), filename="d.txt")
        bodies: list[Any] = [
            "plain text",
            [("tag", "a"), ("tag", "b")],
            aiohttp.BytesPayload(b"payload-bytes"),
            io.BytesIO(b"streamed-upload"),
            form,
        ]
        sizes = []
        async with aiohttp.ClientSession() as s:
            for body in bodies:
                async with s.post(f"{http_server.url}/json", data=body) as r:
                    sizes.append(int((await r.json())["body_len"]))
        return sizes

    with use_cassette("shapes", mode="record", cassette_dir=cassette_dir):
        recorded = asyncio.run(agent())
    requests = [i.request for i in cio.read_cassette(cassette_dir / "shapes.yaml").interactions]
    assert requests[0]["text"] == "plain text"
    assert requests[1]["form"] == {"tag": ["a", "b"]}  # repeated keys kept
    assert requests[2]["text"] == "payload-bytes"
    # A stream cannot be read without consuming the upload: recorded as a marker.
    assert requests[3] == {**requests[3], "body_stream": "BytesIO"}
    assert requests[4]["multipart"] == [{"name": "doc", "filename": "d.txt", "stream": "BytesIO"}]
    hits = len(http_server.hits)
    with use_cassette("shapes", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == recorded
    assert len(http_server.hits) == hits


def test_aiohttp_callable_raise_for_status(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> list[int]:
        seen: list[int] = []

        async def check(resp: Any) -> None:
            seen.append(resp.status)

        async with aiohttp.ClientSession() as s:
            await s.get(f"{http_server.url}/boom", raise_for_status=check)
        return seen

    with use_cassette("check", mode="record", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == [500]
    with use_cassette("check", mode="none", cassette_dir=cassette_dir):
        assert asyncio.run(agent()) == [500]  # the hook runs on the replayed response too


def test_aiohttp_websocket_while_recording_runs_live(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> None:
        async with aiohttp.ClientSession() as s:
            await s.ws_connect(f"{http_server.url}/ws")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with (
            use_cassette("wslive", mode="record", cassette_dir=cassette_dir),
            pytest.raises(aiohttp.WSServerHandshakeError),  # the test server is plain HTTP
        ):
            asyncio.run(agent())
    assert http_server.hits == ["GET /ws"]  # it really went out
    assert any(issubclass(w.category, StreamingNotRecordedWarning) for w in caught)


def test_aiohttp_rejected_url_raises_aiohttps_own_error(cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> None:
        async with aiohttp.ClientSession() as s:
            await s.get("not a url")

    with (
        use_cassette("bad", mode="record", cassette_dir=cassette_dir),
        pytest.raises(aiohttp.InvalidURL),
    ):
        asyncio.run(agent())


def test_aiohttp_unbuildable_response_is_explained(
    http_server: Any, cassette_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    import agenttape.adapters.aiohttp as adapter

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise TypeError("constructor changed")

    monkeypatch.setattr(adapter, "_construct", broken)

    async def agent() -> None:
        async with aiohttp.ClientSession() as s:
            await s.get(f"{http_server.url}/json")

    with (
        use_cassette("unbuildable", mode="record", cassette_dir=cassette_dir),
        pytest.raises(RuntimeError, match="could not build a response"),
    ):
        asyncio.run(agent())


def test_aiohttp_outside_a_session_is_untouched(http_server: Any) -> None:
    aiohttp = pytest.importorskip("aiohttp")

    async def agent() -> int:
        async with aiohttp.ClientSession() as s, s.get(f"{http_server.url}/json") as r:
            return int(r.status)

    assert asyncio.run(agent()) == 200
    assert http_server.hits == ["GET /json"]


# --------------------------------------------------------------------------- #
# urllib3
# --------------------------------------------------------------------------- #


def test_urllib3_record_replay_no_network(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")

    def agent() -> dict[str, Any]:
        http = urllib3.PoolManager()
        out: dict[str, Any] = {}
        r = http.request("GET", f"{http_server.url}/json?q=1", headers={"X-App": "demo"})
        out["get"] = (r.status, json.loads(r.data))
        body = json.dumps({"a": 1}).encode()
        headers = {"Content-Type": "application/json"}
        r = http.request("POST", f"{http_server.url}/json", body=body, headers=headers)
        out["post"] = json.loads(r.data)
        out["gzip"] = json.loads(http.request("GET", f"{http_server.url}/gzip").data)
        out["bin"] = http.request("GET", f"{http_server.url}/bin").data
        out["boom"] = http.request("GET", f"{http_server.url}/boom").status
        r = http.request("GET", f"{http_server.url}/json", preload_content=False)
        out["streamed"] = b"".join(r.stream(16))
        r.release_conn()
        return out

    with use_cassette("u3", mode="record", cassette_dir=cassette_dir):
        recorded = agent()
    assert recorded["get"][0] == 200 and recorded["get"][1]["path"] == "/json?q=1"
    assert recorded["post"]["content_type"] == "application/json"
    assert json.loads(recorded["streamed"])["path"] == "/json"
    assert recorded["gzip"] == {"zipped": True}
    assert recorded["bin"] == bytes(range(256))
    assert recorded["boom"] == 500

    cassette = cio.read_cassette(cassette_dir / "u3.yaml")
    assert [i.kind for i in cassette.interactions] == ["http"] * 6
    assert cassette.interactions[0].request["url"] == f"{http_server.url}/json?q=1"
    assert cassette.interactions[1].request["json"] == {"a": 1}

    hits = len(http_server.hits)
    with use_cassette("u3", mode="none", cassette_dir=cassette_dir):
        assert agent() == recorded
    assert len(http_server.hits) == hits


def test_urllib3_unrecorded_request_fails_closed(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    _empty_cassette(cassette_dir, "empty")
    with (
        use_cassette("empty", mode="none", cassette_dir=cassette_dir),
        pytest.raises(UnmatchedInteractionError),
    ):
        urllib3.PoolManager().request("GET", f"{http_server.url}/json")
    assert http_server.hits == []


def test_urllib3_repeated_headers_survive(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")

    def agent() -> list[str]:
        r = urllib3.PoolManager().request("GET", f"{http_server.url}/cookies")
        return list(r.headers.getlist("Set-Cookie"))

    config = _no_redaction(cassette_dir)
    with use_cassette("hdr", mode="record", config=config):
        assert agent() == ["a=1; Path=/", "b=2; Path=/"]
    with use_cassette("hdr", mode="none", config=config):
        assert agent() == ["a=1; Path=/", "b=2; Path=/"]  # never comma-joined


def test_urllib3_caller_managed_decoding(http_server: Any, cassette_dir: Path) -> None:
    """botocore-style: ``preload_content=False, decode_content=False`` on a pool."""

    urllib3 = pytest.importorskip("urllib3")

    def agent() -> tuple[bytes, Any]:
        pool = urllib3.HTTPConnectionPool(http_server.host, http_server.port)
        r = pool.urlopen("GET", "/gzip", preload_content=False, decode_content=False, retries=False)
        return r.read(), r.headers.get("Content-Encoding")

    with use_cassette("raw", mode="record", cassette_dir=cassette_dir):
        recorded = agent()
    # Decoded bytes with no encoding header: consistent whichever flags were passed.
    assert recorded == (b'{"zipped": true}', None)
    with use_cassette("raw", mode="none", cassette_dir=cassette_dir):
        assert agent() == recorded


def test_urllib3_redirect_through_pool_manager(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")

    def agent() -> str:
        r = urllib3.PoolManager().request("GET", f"{http_server.url}/redirect")
        return str(json.loads(r.data)["path"])

    with use_cassette("u3redir", mode="record", cassette_dir=cassette_dir):
        assert agent() == "/json?after=redirect"
    cassette = cio.read_cassette(cassette_dir / "u3redir.yaml")
    assert [i.response["status_code"] for i in cassette.interactions] == [302, 200]
    hits = len(http_server.hits)
    with use_cassette("u3redir", mode="none", cassette_dir=cassette_dir):
        assert agent() == "/json?after=redirect"
    assert len(http_server.hits) == hits


def test_urllib3_connection_error_is_replayed(cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    import socket

    with socket.socket() as probe:  # a port with nothing listening
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    def agent() -> str:
        pool = urllib3.HTTPConnectionPool("127.0.0.1", closed_port, timeout=2)
        try:
            pool.urlopen("GET", "/", retries=False)
        except urllib3.exceptions.HTTPError as exc:
            return type(exc).__name__
        return "no error"

    with use_cassette("err", mode="record", cassette_dir=cassette_dir):
        recorded = agent()
    assert recorded != "no error"
    with use_cassette("err", mode="none", cassette_dir=cassette_dir):
        assert agent() == recorded  # the same exception type, with no connect attempt


def test_urllib3_request_body_shapes(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    import io

    def agent() -> list[int]:
        pool = urllib3.HTTPConnectionPool(http_server.host, http_server.port)
        sizes = []
        # An explicit length keeps urllib3 from chunk-encoding the file body, which the
        # test server does not decode.
        headers = {"Content-Type": "text/plain", "Content-Length": "9"}
        for body in ("text body", bytearray(b"byte body"), io.BytesIO(b"file body")):
            r = pool.urlopen("POST", "/json", body, headers)
            sizes.append(int(json.loads(r.data)["body_len"]))
        return sizes

    with use_cassette("u3shapes", mode="record", cassette_dir=cassette_dir):
        recorded = agent()
    assert recorded == [9, 9, 9]
    requests = [i.request for i in cio.read_cassette(cassette_dir / "u3shapes.yaml").interactions]
    assert [r.get("text") for r in requests] == ["text body", "byte body", None]
    assert requests[2]["body_stream"] == "BytesIO"  # not consumed just to record it
    hits = len(http_server.hits)
    with use_cassette("u3shapes", mode="none", cassette_dir=cassette_dir):
        assert agent() == recorded
    assert len(http_server.hits) == hits


def test_urllib3_full_url() -> None:
    pytest.importorskip("urllib3")
    from types import SimpleNamespace

    from agenttape.adapters.urllib3 import _full_url

    def pool(scheme: str, host: str, port: int | None) -> Any:
        return SimpleNamespace(scheme=scheme, host=host, port=port)

    assert _full_url(pool("https", "api.example.com", None), "/v1/x?a=1") == (
        "https://api.example.com/v1/x?a=1"
    )
    assert _full_url(pool("https", "api.example.com", 443), "/x") == "https://api.example.com/x"
    assert _full_url(pool("http", "api.example.com", 8080), "x") == "http://api.example.com:8080/x"
    assert _full_url(pool("http", "::1", 8080), "/x") == "http://[::1]:8080/x"
    # Through a proxy the target is already absolute.
    assert _full_url(pool("http", "proxy", 3128), "http://origin.example/x") == (
        "http://origin.example/x"
    )


def test_urllib3_bad_call_raises_urllib3s_own_error(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")
    pool = urllib3.HTTPConnectionPool(http_server.host, http_server.port)
    with (
        use_cassette("badcall", mode="record", cassette_dir=cassette_dir),
        pytest.raises(TypeError),
    ):
        pool.urlopen("GET", "/json", no_such_argument_at_all=1, method="GET")


def test_requests_is_not_recorded_twice(http_server: Any, cassette_dir: Path) -> None:
    """requests sits on urllib3; only the outer (requests) boundary is recorded."""

    requests = pytest.importorskip("requests")
    pytest.importorskip("urllib3")

    def agent() -> tuple[Any, Any]:
        first = requests.get(f"{http_server.url}/json?via=requests", timeout=5)
        return first.json(), requests.get(f"{http_server.url}/gzip", timeout=5).json()

    with use_cassette("rq", mode="record", cassette_dir=cassette_dir):
        recorded = agent()
    assert len(cio.read_cassette(cassette_dir / "rq.yaml").interactions) == 2
    hits = len(http_server.hits)
    with use_cassette("rq", mode="none", cassette_dir=cassette_dir):
        assert agent() == recorded
    assert len(http_server.hits) == hits


def test_urllib3_inside_a_tool_records_only_the_tool(http_server: Any, cassette_dir: Path) -> None:
    urllib3 = pytest.importorskip("urllib3")

    @tool
    def lookup(q: str) -> dict[str, Any]:
        r = urllib3.PoolManager().request("GET", f"{http_server.url}/json?q={q}")
        return dict(json.loads(r.data))

    with use_cassette("u3nest", mode="record", cassette_dir=cassette_dir):
        recorded = lookup("x")
    cassette = cio.read_cassette(cassette_dir / "u3nest.yaml")
    assert [i.kind for i in cassette.interactions] == ["tool"]
    hits = len(http_server.hits)
    with use_cassette("u3nest", mode="none", cassette_dir=cassette_dir):
        assert lookup("x") == recorded
    assert len(http_server.hits) == hits


# --------------------------------------------------------------------------- #
# httpx2
# --------------------------------------------------------------------------- #


def test_httpx2_record_replay_no_network(http_server: Any, cassette_dir: Path) -> None:
    httpx2 = pytest.importorskip("httpx2")

    def agent() -> dict[str, Any]:
        with httpx2.Client() as client:
            return {
                "get": client.get(f"{http_server.url}/json?q=1").json(),
                "post": client.post(f"{http_server.url}/json", json={"a": 1}).json(),
                "gzip": client.get(f"{http_server.url}/gzip").json(),
            }

    async def async_agent() -> Any:
        async with httpx2.AsyncClient() as client:
            return (await client.get(f"{http_server.url}/json?async=1")).json()

    with use_cassette("hx2", mode="record", cassette_dir=cassette_dir):
        recorded = (agent(), asyncio.run(async_agent()))
    cassette = cio.read_cassette(cassette_dir / "hx2.yaml")
    assert [i.kind for i in cassette.interactions] == ["http"] * 4
    hits = len(http_server.hits)
    with use_cassette("hx2", mode="none", cassette_dir=cassette_dir):
        assert (agent(), asyncio.run(async_agent())) == recorded
    assert len(http_server.hits) == hits


def test_httpx2_unrecorded_request_fails_closed(http_server: Any, cassette_dir: Path) -> None:
    httpx2 = pytest.importorskip("httpx2")
    _empty_cassette(cassette_dir, "empty")
    with (
        use_cassette("empty", mode="none", cassette_dir=cassette_dir),
        pytest.raises(UnmatchedInteractionError),
    ):
        httpx2.get(f"{http_server.url}/json")
    assert http_server.hits == []


def test_httpx_shaped_adapters_do_not_double_wrap() -> None:
    """Two adapters resolving to the same classes (``alias_httpx()``) patch once."""

    pytest.importorskip("httpx")
    import httpx

    from agenttape.adapters.http import HttpxAdapter

    first, second = HttpxAdapter(), HttpxAdapter()
    original = httpx.Client.send
    first.install(None)
    try:
        wrapped = httpx.Client.send
        assert wrapped is not original
        second.install(None)
        assert httpx.Client.send is wrapped  # already ours: left alone
        second.uninstall()
        assert httpx.Client.send is wrapped
    finally:
        first.uninstall()
    assert httpx.Client.send is original


def test_openai_sdk_on_httpx2_does_not_leak(http_server: Any, cassette_dir: Path) -> None:
    """An OpenAI SDK whose default transport is httpx2 must still replay offline.

    ``chat.completions.parse`` skips the ``create`` patch, so it is the raw-HTTP layer
    that has to catch it — and before the httpx2 adapter existed, nothing did.
    """

    pytest.importorskip("httpx2")
    openai = pytest.importorskip("openai")
    import openai._base_client as base_client

    if not hasattr(base_client, "httpx2"):
        pytest.skip("this OpenAI SDK does not use httpx2")

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    hits: list[str] = []

    class FakeOpenAI(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            hits.append(self.path)
            body = json.dumps(
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-5.5",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": '{"city": "Paris"}'},
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        from pydantic import BaseModel

        class City(BaseModel):
            city: str

        def agent() -> Any:
            client = openai.OpenAI(
                api_key="sk-test-secret-abcdefghijklmnopqrstuvwxyz",
                base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
                max_retries=0,
            )
            done = client.chat.completions.parse(
                model="gpt-5.5",
                messages=[{"role": "user", "content": "where?"}],
                response_format=City,
            )
            return done.choices[0].message.parsed

        with use_cassette("oa", mode="record", cassette_dir=cassette_dir):
            recorded = agent()
        assert recorded == City(city="Paris") and len(hits) == 1
        with use_cassette("oa", mode="none", cassette_dir=cassette_dir):
            assert agent() == recorded
        assert len(hits) == 1  # replay made no call
    finally:
        server.shutdown()
        server.server_close()
