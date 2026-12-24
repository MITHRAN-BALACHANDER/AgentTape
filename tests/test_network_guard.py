"""``ignore_hosts`` and the strict ``block_network`` guard."""

from __future__ import annotations

import asyncio
import http.client
import socket
import threading
from pathlib import Path
from typing import Any

import pytest

import agenttape
import agenttape.cassette as cio
from agenttape import netguard, tool, use_cassette
from agenttape.config import Config
from agenttape.errors import ConfigError, NetworkBlockedError, UnmatchedInteractionError
from agenttape.hosts import HostRules, default_port


def _empty_cassette(cassette_dir: Path, name: str) -> None:
    (cassette_dir / f"{name}.yaml").write_text("version: '1'\ninteractions: []\n", encoding="utf-8")


def _connect(host: str, port: int) -> str:
    with socket.create_connection((host, port), timeout=5):
        return "connected"


# -- host patterns ---------------------------------------------------------- #


@pytest.mark.parametrize(
    ("pattern", "host", "port", "expected"),
    [
        ("api.example.com", "api.example.com", 443, True),
        ("api.example.com", "API.Example.COM.", 8080, True),  # case, trailing dot, any port
        ("api.example.com", "other.example.com", 443, False),
        ("*.example.com", "telemetry.example.com", 443, True),
        ("*.example.com", "example.com", 443, False),
        ("localhost:5432", "localhost", 5432, True),
        ("localhost:5432", "localhost", 6379, False),
        ("localhost:5432", "localhost", None, False),
        ("127.0.0.1", "127.0.0.1", 9000, True),
        ("::1", "::1", 9000, True),
        ("[::1]", "[::1]", 9000, True),
        ("[::1]:8080", "::1", 8080, True),
        ("[::1]:8080", "::1", 9000, False),
    ],
)
def test_host_rules(pattern: str, host: str, port: int | None, expected: bool) -> None:
    assert HostRules([pattern]).matches(host, port) is expected


def test_host_rules_empty_and_missing_host() -> None:
    assert not HostRules()
    assert not HostRules(["  "])  # blank entries are dropped
    assert HostRules(["a.com"])
    assert HostRules(["a.com"]).matches(None) is False
    assert HostRules().matches("a.com") is False
    assert HostRules(["a.com", "b.com:1"]).patterns == ("a.com", "b.com:1")


def test_default_port() -> None:
    assert default_port("https") == 443 and default_port("HTTP") == 80
    assert default_port("wss") == 443 and default_port("ftp") is None and default_port(None) is None


# -- configuration ---------------------------------------------------------- #


def test_config_reads_ignore_hosts_and_block_network(tmp_path: Path) -> None:
    (tmp_path / "agenttape.toml").write_text(
        'ignore_hosts = ["telemetry.example.com", "localhost:5432"]\nblock_network = true\n',
        encoding="utf-8",
    )
    cfg = Config.from_file(tmp_path / "agenttape.toml")
    assert cfg.ignore_hosts == ("telemetry.example.com", "localhost:5432")
    assert cfg.block_network is True
    assert Config().ignore_hosts == () and Config().block_network is False  # off by default


def test_config_rejects_bad_values() -> None:
    with pytest.raises(ConfigError, match="ignore_hosts"):
        Config.from_mapping({"ignore_hosts": "telemetry.example.com"})  # a bare string
    with pytest.raises(ConfigError, match="block_network"):
        Config.from_mapping({"block_network": "yes"})


def test_per_call_arguments_override_the_config(cassette_dir: Path) -> None:
    cfg = Config(cassette_dir=cassette_dir, ignore_hosts=("from.config",), block_network=True)
    inherited = agenttape.Session("s", config=cfg)
    assert inherited.ignores_host("from.config") and inherited.block_network
    explicit = agenttape.Session("s", config=cfg, ignore_hosts=["from.call"], block_network=False)
    assert explicit.ignores_host("from.call") and not explicit.ignores_host("from.config")
    assert explicit.block_network is False


def test_init_scaffold_documents_the_options(tmp_path: Path) -> None:
    from agenttape.cli import main

    assert main(["init", "--dir", str(tmp_path)]) == 0
    text = (tmp_path / "agenttape.toml").read_text(encoding="utf-8")
    assert "# ignore_hosts = " in text and "# block_network = true" in text
    cfg = Config.from_file(tmp_path / "agenttape.toml")  # commented out: still the defaults
    assert cfg.ignore_hosts == () and cfg.block_network is False


# -- ignore_hosts ----------------------------------------------------------- #


def test_ignored_host_passes_through_and_is_never_recorded(
    http_server: Any, cassette_dir: Path
) -> None:
    httpx = pytest.importorskip("httpx")
    requests = pytest.importorskip("requests")
    urllib3 = pytest.importorskip("urllib3")

    def agent() -> None:
        httpx.get(f"{http_server.url}/json")
        requests.get(f"{http_server.url}/json", timeout=5)
        urllib3.PoolManager().request("GET", f"{http_server.url}/json")

    with use_cassette("ign", mode="record", cassette_dir=cassette_dir, ignore_hosts=["127.0.0.1"]):
        agent()
    assert len(http_server.hits) == 3
    assert cio.read_cassette(cassette_dir / "ign.yaml").interactions == []

    # In replay the ignored host is still reached for real: it is outside the tape.
    pattern = f"127.0.0.1:{http_server.port}"
    with use_cassette("ign", mode="none", cassette_dir=cassette_dir, ignore_hosts=[pattern]):
        agent()
    assert len(http_server.hits) == 6


def test_ignore_hosts_is_specific_to_the_pattern(http_server: Any, cassette_dir: Path) -> None:
    httpx = pytest.importorskip("httpx")
    _empty_cassette(cassette_dir, "other")
    with (
        use_cassette("other", mode="none", cassette_dir=cassette_dir, ignore_hosts=["127.0.0.1:1"]),
        pytest.raises(UnmatchedInteractionError),
    ):
        httpx.get(f"{http_server.url}/json")
    assert http_server.hits == []


def test_ignored_host_in_aiohttp(http_server: Any, cassette_dir: Path) -> None:
    aiohttp = pytest.importorskip("aiohttp")
    _empty_cassette(cassette_dir, "aioign")

    async def agent() -> int:
        async with aiohttp.ClientSession() as s, s.get(f"{http_server.url}/json") as r:
            return int(r.status)

    with use_cassette("aioign", mode="none", cassette_dir=cassette_dir, ignore_hosts=["127.0.0.1"]):
        assert asyncio.run(agent()) == 200
    assert http_server.hits == ["GET /json"]


# -- block_network ---------------------------------------------------------- #


def test_block_network_stops_what_no_adapter_sees(http_server: Any, cassette_dir: Path) -> None:
    _empty_cassette(cassette_dir, "strict")

    def stdlib_http() -> int:
        conn = http.client.HTTPConnection(http_server.host, http_server.port, timeout=5)
        conn.request("GET", "/json")
        return conn.getresponse().status

    async def asyncio_stream() -> None:
        _, writer = await asyncio.open_connection(http_server.host, http_server.port)
        writer.close()

    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        with pytest.raises(NetworkBlockedError) as excinfo:
            _connect(http_server.host, http_server.port)
        with pytest.raises(NetworkBlockedError):
            stdlib_http()
        with pytest.raises(NetworkBlockedError):
            asyncio.run(asyncio_stream())
    assert http_server.hits == []
    assert excinfo.value.host == http_server.host and excinfo.value.port == http_server.port
    assert "ignore_hosts" in str(excinfo.value) and "@agenttape.tool" in str(excinfo.value)
    assert not isinstance(excinfo.value, OSError)  # must not look like a retryable failure

    # The same connection is untouched once the session is over, or without the flag.
    assert _connect(http_server.host, http_server.port) == "connected"
    with use_cassette("strict", mode="none", cassette_dir=cassette_dir):
        assert _connect(http_server.host, http_server.port) == "connected"


def test_block_network_restores_the_socket_module(http_server: Any, cassette_dir: Path) -> None:
    _empty_cassette(cassette_dir, "strict")
    original_getaddrinfo = socket.getaddrinfo
    owned_before = "connect" in vars(socket.socket)
    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        assert "connect" in vars(socket.socket)
        with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
            pass
        assert "connect" in vars(socket.socket)  # still armed for the outer session
    assert ("connect" in vars(socket.socket)) is owned_before
    assert socket.getaddrinfo is original_getaddrinfo


def test_block_network_covers_threads_without_a_session(
    http_server: Any, cassette_dir: Path
) -> None:
    """A worker thread does not inherit the session; a replay-only one still guards it."""

    _empty_cassette(cassette_dir, "strict")
    outcome: dict[str, Any] = {}

    def work() -> None:
        try:
            outcome["result"] = _connect(http_server.host, http_server.port)
        except BaseException as exc:
            outcome["result"] = exc

    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
    assert isinstance(outcome["result"], NetworkBlockedError)


def test_block_network_respects_ignore_hosts(http_server: Any, cassette_dir: Path) -> None:
    _empty_cassette(cassette_dir, "strict")
    for pattern in ("127.0.0.1", f"127.0.0.1:{http_server.port}"):
        with use_cassette(
            "strict",
            mode="none",
            cassette_dir=cassette_dir,
            block_network=True,
            ignore_hosts=[pattern],
        ):
            assert _connect(http_server.host, http_server.port) == "connected"
    # A host *name* still matches at connect time, when only its address is left.
    with use_cassette(
        "strict",
        mode="none",
        cassette_dir=cassette_dir,
        block_network=True,
        ignore_hosts=["localhost"],
    ):
        assert _connect("localhost", http_server.port) == "connected"
    with (
        use_cassette(
            "strict",
            mode="none",
            cassette_dir=cassette_dir,
            block_network=True,
            ignore_hosts=["127.0.0.1:1"],
        ),
        pytest.raises(NetworkBlockedError),
    ):
        _connect(http_server.host, http_server.port)


def test_block_network_lets_an_ignored_http_request_through(
    http_server: Any, cassette_dir: Path
) -> None:
    httpx = pytest.importorskip("httpx")
    _empty_cassette(cassette_dir, "strict")
    with use_cassette(
        "strict",
        mode="none",
        cassette_dir=cassette_dir,
        block_network=True,
        ignore_hosts=["127.0.0.1"],
    ):
        assert httpx.get(f"{http_server.url}/json").status_code == 200
    assert http_server.hits == ["GET /json"]


def test_block_network_never_blocks_a_recording(http_server: Any, cassette_dir: Path) -> None:
    with use_cassette("rec", mode="record", cassette_dir=cassette_dir, block_network=True):
        assert "connect" not in vars(socket.socket)  # nothing to guard: not even armed
        assert _connect(http_server.host, http_server.port) == "connected"


def test_block_network_allows_a_live_boundary(http_server: Any, cassette_dir: Path) -> None:
    @tool
    def ping() -> str:
        return _connect(http_server.host, http_server.port)

    with use_cassette("live", mode="record", cassette_dir=cassette_dir):
        assert ping() == "connected"

    # Frozen: the tool never runs, so there is nothing to block.
    with use_cassette("live", mode="none", cassette_dir=cassette_dir, block_network=True):
        assert ping() == "connected"
    # Live: its own connection is expected and let through...
    with use_cassette(
        "live", mode="none", cassette_dir=cassette_dir, block_network=True, live={"ping"}
    ):
        assert ping() == "connected"
        # ...but a connection outside any live boundary is still a leak.
        with pytest.raises(NetworkBlockedError):
            _connect(http_server.host, http_server.port)


def test_inner_recording_session_is_not_blocked_by_an_outer_strict_one(
    http_server: Any, cassette_dir: Path
) -> None:
    _empty_cassette(cassette_dir, "strict")
    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        with use_cassette("inner", mode="record", cassette_dir=cassette_dir):
            assert _connect(http_server.host, http_server.port) == "connected"
        with pytest.raises(NetworkBlockedError):
            _connect(http_server.host, http_server.port)


def test_guard_ignores_local_and_datagram_sockets(cassette_dir: Path) -> None:
    _empty_cassette(cassette_dir, "strict")
    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        # UDP "connect" sends nothing and is how statsd / DNS clients work.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.connect(("127.0.0.1", 9))
        left, right = socket.socketpair()
        left.close()
        right.close()


def test_block_network_allows_pythons_own_socketpair(
    cassette_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has no native socketpair: Python builds one from a loopback TCP
    connection, and asyncio needs one for every event loop. Strict mode must not
    mistake that plumbing for a leak. Simulated here by forcing the same code path."""

    fallback = getattr(socket, "_fallback_socketpair", None)
    if fallback is None:
        pytest.skip("this Python has no pure-Python socketpair to exercise")
    monkeypatch.setattr(socket, "socketpair", fallback)
    _empty_cassette(cassette_dir, "strict")
    with use_cassette("strict", mode="none", cassette_dir=cassette_dir, block_network=True):
        left, right = socket.socketpair()
        left.close()
        right.close()
        asyncio.run(asyncio.sleep(0))  # creating an event loop makes a socketpair
    assert socket.socketpair is fallback  # the guard put back what it found


def test_guard_check_is_a_no_op_when_nothing_is_armed() -> None:
    netguard.check("203.0.113.1", 443)  # no session anywhere: must not raise
    with netguard.allowing():
        netguard.check("203.0.113.1", 443)
