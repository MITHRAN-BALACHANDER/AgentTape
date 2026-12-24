"""The strict network guard behind ``block_network``.

The adapters already make replay fail closed for the HTTP stacks AgentTape patches:
an unrecorded request raises :class:`UnmatchedInteractionError` instead of going out.
This guard is the belt to those braces. While it is armed, any *other* outbound TCP
connection made during a replay — a library AgentTape has no adapter for, a raw
socket, a database driver — raises :class:`NetworkBlockedError` before a single
byte leaves the machine.

A connection is let through when any of these holds:

* no armed session governs the calling context;
* the governing session records new interactions (real calls are expected);
* a boundary is executing for real in this context (a ``live`` boundary's own call);
* an adapter is passing a request through for an ignored host (:func:`allowing`);
* the destination matches the session's ``ignore_hosts``.

Scope, stated honestly: this is defence in depth, not a sandbox. It sees Python
sockets — TCP over IPv4/IPv6 — and so covers the standard library, urllib3, httpx,
aiohttp and anything else built on them. It cannot see connections made in C below
the socket module (gRPC's core, uvloop, some database drivers), and it deliberately
ignores Unix-domain and datagram sockets (local IPC, DNS, statsd).
"""

from __future__ import annotations

import contextlib
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from .errors import NetworkBlockedError

if TYPE_CHECKING:
    from .recorder import Session

_lock = threading.RLock()
# Sessions that asked for block_network, in the order they were entered.
_armed: list[Session] = []
_restores: list[Callable[[], None]] = []

# IP -> host names that resolved to it, so a hostname pattern in ignore_hosts still
# matches at connect time, when only the address is left. Bounded: a long-lived
# process must not grow this without limit.
_names_by_ip: dict[str, set[str]] = {}
_MAX_TRACKED_IPS = 4096

# > 0 while an adapter is deliberately passing a request through to the network.
_allow_depth: ContextVar[int] = ContextVar("agenttape_netguard_allow", default=0)

_INET_FAMILIES = (socket.AF_INET, socket.AF_INET6)


@contextlib.contextmanager
def allowing() -> Iterator[None]:
    """Let connections out for the duration of an adapter's deliberate pass-through.

    Used when an adapter hands a request for an ignored host to the real library:
    the adapter knows the host name, which the guard may no longer be able to
    recover from the bare address it sees at connect time.
    """

    token = _allow_depth.set(_allow_depth.get() + 1)
    try:
        yield
    finally:
        _allow_depth.reset(token)


def arm(session: Session) -> None:
    """Start guarding on behalf of ``session`` (patches install on the first one)."""

    with _lock:
        if not _armed:
            _restores.extend(_install())
        _armed.append(session)


def disarm(session: Session) -> None:
    """Stop guarding on behalf of ``session`` (patches restore after the last one)."""

    with _lock:
        with contextlib.suppress(ValueError):
            _armed.remove(session)
        if not _armed:
            while _restores:
                restore = _restores.pop()
                with contextlib.suppress(Exception):
                    restore()
            _names_by_ip.clear()


def check(host: Any, port: Any) -> None:
    """Raise :class:`NetworkBlockedError` if connecting to ``host:port`` is a leak."""

    session = _governing_session()
    if session is None or _allow_depth.get() > 0:
        return
    engine = session.engine
    if engine.flags.record_new or engine.nested():
        return
    address = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
    port_number = port if isinstance(port, int) else None
    with _lock:
        names = (address, *sorted(_names_by_ip.get(address, ())))
    if any(session.ignores_host(name, port_number) for name in names):
        return
    raise NetworkBlockedError(address, port_number, names=names)


def _governing_session() -> Session | None:
    from .recorder import active_session

    current = active_session()
    if current is not None:
        # The innermost session in this context decides: a recording session nested
        # inside a strict one is meant to reach the network.
        return current if current.block_network else None
    # No session here — a worker thread, or a task started outside the session. A
    # strict session that can never execute anything still owns the whole process.
    with _lock:
        for session in reversed(_armed):
            if session.engine.replay_only():
                return session
    return None


def _remember(host: Any, results: Any) -> None:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str) or not host:
        return
    with _lock:
        if len(_names_by_ip) >= _MAX_TRACKED_IPS:
            _names_by_ip.clear()
        for entry in results:
            try:
                address = entry[4][0]
            except (IndexError, TypeError):
                continue
            if isinstance(address, str) and address != host:
                _names_by_ip.setdefault(address, set()).add(host)


def _patch(target: Any, name: str, replacement: Any) -> Callable[[], None]:
    """Set ``target.name`` and return a callable that puts things back exactly.

    ``socket.socket`` inherits ``connect`` from its C base class, so "restoring" by
    assignment would leave a new attribute behind; if the name was not defined on
    ``target`` itself, the restore deletes it again instead.
    """

    owned = name in vars(target)
    original = getattr(target, name)
    setattr(target, name, replacement)

    def restore() -> None:
        if owned:
            setattr(target, name, original)
        else:
            delattr(target, name)

    return restore


def _install() -> list[Callable[[], None]]:
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex
    orig_getaddrinfo = socket.getaddrinfo

    def connect(sock: socket.socket, address: Any) -> Any:
        _check_socket(sock, address)
        return orig_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> Any:
        _check_socket(sock, address)
        return orig_connect_ex(sock, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        results = orig_getaddrinfo(host, *args, **kwargs)
        _remember(host, results)
        return results

    restores = [
        _patch(socket.socket, "connect", connect),
        _patch(socket.socket, "connect_ex", connect_ex),
        _patch(socket, "getaddrinfo", getaddrinfo),
    ]
    orig_socketpair = getattr(socket, "socketpair", None)
    if orig_socketpair is not None:

        def socketpair(*args: Any, **kwargs: Any) -> Any:
            # Where the platform has no native socketpair (Windows), Python builds one
            # out of a loopback TCP connection — and asyncio does that for every event
            # loop it creates. That is plumbing, not traffic, so let it through.
            with allowing():
                return orig_socketpair(*args, **kwargs)

        restores.append(_patch(socket, "socketpair", socketpair))
    if sys.platform == "win32":  # pragma: no cover - exercised on Windows CI only
        restores.extend(_install_proactor())
    return restores


def _install_proactor() -> list[Callable[[], None]]:  # pragma: no cover - Windows only
    """Guard the Windows proactor loop, which connects through IOCP, not ``connect``."""

    try:
        from asyncio.proactor_events import BaseProactorEventLoop
    except Exception:
        return []
    orig = getattr(BaseProactorEventLoop, "sock_connect", None)
    if orig is None:
        return []

    async def sock_connect(loop: Any, sock: Any, address: Any) -> Any:
        _check_socket(sock, address)
        return await orig(loop, sock, address)

    return [_patch(BaseProactorEventLoop, "sock_connect", sock_connect)]


def _check_socket(sock: Any, address: Any) -> None:
    try:
        if sock.family not in _INET_FAMILIES or sock.type != socket.SOCK_STREAM:
            return
        host, port = address[0], address[1]
    except Exception:
        return
    check(host, port)


__all__ = ["allowing", "arm", "check", "disarm"]
