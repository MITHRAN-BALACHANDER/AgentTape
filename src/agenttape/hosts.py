"""Host patterns for ``ignore_hosts``.

``ignore_hosts`` names the hosts AgentTape leaves alone entirely: the HTTP adapters
pass their requests straight through (never recorded, never matched), and the strict
network guard (``block_network``) lets connections to them out. It exists for traffic
that is not part of the agent's behaviour — telemetry exporters, a local database —
and would otherwise either bloat cassettes or fail replay.

A pattern is a host name or IP address, optionally with a port:

* ``api.example.com`` — that host, any port.
* ``*.example.com`` — shell-style wildcard (does not match the bare ``example.com``).
* ``localhost:5432`` — that host on that port only.
* ``127.0.0.1``, ``::1``, ``[::1]:8080`` — IP literals; IPv6 needs brackets with a port.

Matching is case-insensitive.
"""

from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatchcase

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def default_port(scheme: str | None) -> int | None:
    """Return the well-known port for ``scheme`` (``None`` if it has none)."""

    return _DEFAULT_PORTS.get((scheme or "").lower())


def _normalize_host(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.rstrip(".")


def _parse_pattern(pattern: str) -> tuple[str, int | None]:
    """Split a pattern into ``(host_pattern, port)``; ``port`` is ``None`` for any."""

    text = pattern.strip()
    if text.startswith("["):  # bracketed IPv6, optionally followed by :port
        addr, _, rest = text[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
        return _normalize_host(addr), int(port) if port.isdigit() else None
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        if port.isdigit():
            return _normalize_host(host), int(port)
    # No port: a plain name, an IPv4 literal, or a bare IPv6 literal.
    return _normalize_host(text), None


class HostRules:
    """A compiled set of ``ignore_hosts`` patterns."""

    __slots__ = ("_rules", "patterns")

    def __init__(self, patterns: Iterable[str] = ()) -> None:
        self.patterns: tuple[str, ...] = tuple(str(p) for p in patterns if str(p).strip())
        self._rules: tuple[tuple[str, int | None], ...] = tuple(
            _parse_pattern(p) for p in self.patterns
        )

    def __bool__(self) -> bool:
        return bool(self._rules)

    def matches(self, host: str | None, port: int | None = None) -> bool:
        """True if ``host`` (on ``port``, when a pattern names one) is ignored."""

        if not host or not self._rules:
            return False
        name = _normalize_host(host)
        for host_pattern, port_pattern in self._rules:
            if port_pattern is not None and port_pattern != port:
                continue
            if fnmatchcase(name, host_pattern):
                return True
        return False


__all__ = ["HostRules", "default_port"]
