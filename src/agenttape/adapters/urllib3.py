"""Raw HTTP adapter for ``urllib3``.

Patches ``HTTPConnectionPool.urlopen`` — the method every urllib3 request ends in,
whether it came through ``PoolManager``, ``urllib3.request`` or a library that
drives urllib3 itself (botocore, the Pinecone and Elasticsearch clients, and many
others) — so those calls are recorded and replayed as ``http`` interactions.

``requests`` also sits on urllib3, but it is intercepted one level up by
:class:`~agenttape.adapters.http.RequestsAdapter`; while that boundary executes, the
urllib3 call underneath is left alone (the engine's re-entrancy rule), so nothing
is recorded twice.

Notes on fidelity:

* The body is always read in full and recorded **decoded**, with the wire-encoding
  headers dropped — the same convention as the other raw-HTTP adapters. The
  response handed back is a real ``urllib3.HTTPResponse`` that honours the caller's
  ``preload_content`` choice, so ``.data``, ``.read()``, ``.stream()`` and
  ``.json()`` all work.
* Retries and same-host redirects happen inside the one recorded call; cross-host
  redirects driven by ``PoolManager`` are separate ``urlopen`` calls and are
  recorded hop by hop.
"""

from __future__ import annotations

import functools
import inspect
import io
from collections.abc import Callable
from typing import Any

from .. import netguard
from ..hosts import default_port
from ..recorder import active_session
from .base import Adapter, RefCountedPatch
from .http import (
    _clean_headers,
    _clean_response_headers,
    _content_type,
    _decode_body,
    _encode_body,
    _expand_header_pairs,
    _host_of,
)


class Urllib3Adapter(Adapter):
    name = "urllib3"

    def __init__(self) -> None:
        self._patch = RefCountedPatch()

    def available(self) -> bool:
        try:
            import urllib3  # noqa: F401
        except Exception:
            return False
        return True

    def install(self, session: Any) -> None:
        self._patch.acquire(self._do_install)

    def uninstall(self) -> None:
        self._patch.release()

    def _do_install(self) -> list[Callable[[], None]]:
        import urllib3
        from urllib3.connectionpool import HTTPConnectionPool

        orig = HTTPConnectionPool.urlopen
        signature = inspect.signature(orig)

        @functools.wraps(orig)
        def urlopen(pool: Any, method: str, url: str, *args: Any, **kwargs: Any) -> Any:
            session = active_session()
            # Nested inside a boundary that is already executing for real (requests'
            # own adapter, a recorded tool, urllib3's internal retry/redirect
            # recursion): that boundary owns the call, so stay out of it.
            if session is None or session.engine.nested():
                return orig(pool, method, url, *args, **kwargs)
            try:
                bound = signature.bind(pool, method, url, *args, **kwargs)
            except TypeError:
                return orig(pool, method, url, *args, **kwargs)  # let urllib3 raise
            full_url = _full_url(pool, url)
            scheme = getattr(pool, "scheme", "http")
            if session.ignores_host(pool.host, pool.port or default_port(scheme)):
                with netguard.allowing():
                    return orig(pool, method, url, *args, **kwargs)

            headers = _argument(signature, bound, "headers", None)
            if headers is None:
                headers = getattr(pool, "headers", None) or {}
            request = {
                "method": str(method).upper(),
                "url": full_url,
                "headers": _clean_headers(headers),
                **_request_body(_argument(signature, bound, "body", None), headers),
            }
            preload = bool(_argument(signature, bound, "preload_content", True))
            decode = bool(_argument(signature, bound, "decode_content", True))

            def executor() -> Any:
                # Take over reading the body so it is always captured decoded,
                # whatever preload / decode flags the caller asked for.
                _set_argument(signature, bound, "preload_content", False)
                resp = orig(*bound.args, **bound.kwargs)
                try:
                    body = resp.read(decode_content=True)
                finally:
                    resp.release_conn()
                return _dump(resp, body)

            recorded = session.engine.intercept(
                "http", request, boundary=_host_of(full_url), executor=executor
            )
            return _build(
                urllib3,
                recorded,
                method=str(method).upper(),
                url=full_url,
                preload=preload,
                decode=decode,
                retries=_argument(signature, bound, "retries", None),
            )

        HTTPConnectionPool.urlopen = urlopen  # type: ignore[method-assign]
        return [lambda: setattr(HTTPConnectionPool, "urlopen", orig)]


# ``preload_content`` / ``decode_content`` are named parameters of ``urlopen`` in
# urllib3 2.x but travel in ``**response_kw`` in 1.26, so look in both places.


def _var_keyword(signature: inspect.Signature) -> str | None:
    for name, param in signature.parameters.items():
        if param.kind is param.VAR_KEYWORD:
            return name
    return None


def _argument(
    signature: inspect.Signature, bound: inspect.BoundArguments, name: str, default: Any
) -> Any:
    if name in bound.arguments:
        return bound.arguments[name]
    extra = _var_keyword(signature)
    if extra is not None:
        return (bound.arguments.get(extra) or {}).get(name, default)
    return default


def _set_argument(
    signature: inspect.Signature, bound: inspect.BoundArguments, name: str, value: Any
) -> None:
    extra = _var_keyword(signature)
    if name in signature.parameters or extra is None:
        bound.arguments[name] = value
    else:
        bound.arguments[extra] = {**(bound.arguments.get(extra) or {}), name: value}


def _full_url(pool: Any, url: str) -> str:
    """Absolute URL for a pool-relative request target."""

    if "://" in url.split("?", 1)[0]:  # already absolute (requests through a proxy)
        return url
    scheme = getattr(pool, "scheme", "http")
    host = str(pool.host)
    if ":" in host and not host.startswith("["):  # bare IPv6 literal
        host = f"[{host}]"
    port = pool.port
    netloc = host if port is None or port == default_port(scheme) else f"{host}:{port}"
    path = url if url.startswith("/") else f"/{url}"
    return f"{scheme}://{netloc}{path}"


def _request_body(body: Any, headers: Any) -> dict[str, Any]:
    ctype = _content_type(headers)
    if body is None:
        return {}
    if isinstance(body, (bytes, bytearray, memoryview)):
        return _encode_body(bytes(body), ctype)
    if isinstance(body, str):
        # urllib3 (via http.client) encodes str bodies as ISO-8859-1 on the wire.
        try:
            return _encode_body(body.encode("iso-8859-1"), ctype)
        except UnicodeEncodeError:
            return _encode_body(body.encode("utf-8"), ctype)
    # A file object or an iterator: reading it here would consume the upload.
    return {"body_stream": type(body).__name__}


def _dump(resp: Any, body: bytes) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status_code": resp.status,
        "headers": _clean_response_headers(resp.headers),
        "reason": resp.reason or "",
        **_encode_body(body, _content_type(resp.headers)),
    }
    version = getattr(resp, "version", 0)
    if isinstance(version, int) and version not in (0, 11):
        payload["version"] = version
    return payload


def _build(
    urllib3_mod: Any,
    payload: dict[str, Any],
    *,
    method: str,
    url: str,
    preload: bool,
    decode: bool,
    retries: Any,
) -> Any:
    from urllib3._collections import HTTPHeaderDict

    headers = HTTPHeaderDict()
    for key, value in _expand_header_pairs(payload.get("headers", {})):
        headers.add(key, value)
    kwargs: dict[str, Any] = {
        "body": io.BytesIO(_decode_body(payload)),
        "headers": headers,
        "status": int(payload.get("status_code", 200)),
        "version": int(payload.get("version", 11)),
        "reason": str(payload.get("reason") or ""),
        "preload_content": preload,
        "decode_content": decode,
        "request_method": method,
        "request_url": url,
    }
    # ``PoolManager`` reads ``response.retries`` when it follows a redirect.
    if retries is not None and not isinstance(retries, (bool, int)):
        kwargs["retries"] = retries
    return urllib3_mod.HTTPResponse(**kwargs)
