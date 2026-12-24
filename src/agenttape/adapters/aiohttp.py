"""Raw HTTP adapter for ``aiohttp``.

Patches ``ClientSession._request`` — the one method every ``session.get`` /
``session.post`` / ``session.request`` call funnels through — so any code or SDK
built on aiohttp is recorded and replayed as an ``http`` interaction, in the same
cassette shape as the httpx / requests fallback.

Without this adapter aiohttp traffic was invisible to AgentTape: it ran for real
during replay. That is exactly the "silent side effect" the project promises never
to perform, so an unrecorded aiohttp request in replay now raises
:class:`~agenttape.errors.UnmatchedInteractionError` like every other boundary.

Notes on fidelity:

* The response handed back is a genuine ``aiohttp.ClientResponse`` (or the
  session's own ``response_class``), rebuilt from the recording in *both* record and
  replay, so ``await resp.json()``, ``resp.text()``, ``resp.read()``,
  ``resp.content`` and ``async with`` all behave as usual.
* ``raise_for_status`` (per request or per session) is applied to that rebuilt
  response, so an HTTP error raises a real ``ClientResponseError`` in replay too.
* Redirects are followed by aiohttp itself while recording; the final response is
  what gets recorded, along with the status and URL of each hop (``resp.history``).
* WebSocket upgrades and ``text/event-stream`` responses cannot be captured as one
  deterministic body. They run live when the boundary is allowed to execute and are
  not recorded; in offline replay the WebSocket case raises
  :class:`~agenttape.errors.StreamingReplayError` and the event-stream case is
  simply unmatched.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import inspect
import json
import warnings
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlencode

from .. import netguard
from ..engine import Unrecorded
from ..errors import StreamingNotRecordedWarning, StreamingReplayError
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

_WS_REPLAY_MSG = (
    "A WebSocket connection was opened through aiohttp during offline replay. A "
    "WebSocket cannot be reconstructed from a recording and AgentTape will not "
    "silently open a real one. Wrap the code that uses it with @agenttape.tool, or "
    "mark its boundary live."
)
_WS_LIVE_MSG = (
    "A WebSocket connection opened through aiohttp is running live and is NOT "
    "recorded by AgentTape (a socket conversation cannot be replayed "
    "deterministically). Wrap the code that uses it with @agenttape.tool to record it."
)
_SSE_LIVE_MSG = (
    "An aiohttp response with Content-Type text/event-stream is being passed through "
    "live and is NOT recorded by AgentTape (an open-ended event stream cannot be "
    "captured as one response). Wrap the code that consumes it with @agenttape.tool "
    "to record it."
)


class AiohttpAdapter(Adapter):
    name = "aiohttp"

    def __init__(self) -> None:
        self._patch = RefCountedPatch()

    def available(self) -> bool:
        try:
            import aiohttp  # noqa: F401
        except Exception:
            return False
        return True

    def install(self, session: Any) -> None:
        self._patch.acquire(self._do_install)

    def uninstall(self) -> None:
        self._patch.release()

    def _do_install(self) -> list[Callable[[], None]]:
        import aiohttp

        client_session = aiohttp.ClientSession
        orig = client_session._request

        @functools.wraps(orig)
        async def _request(self_obj: Any, method: str, str_or_url: Any, **kwargs: Any) -> Any:
            session = active_session()
            # Nested inside a boundary that is already executing for real (a recorded
            # tool, an SDK adapter): that boundary owns the call, so stay out of it.
            if session is None or session.engine.nested():
                return await orig(self_obj, method, str_or_url, **kwargs)
            try:
                url = _resolve_url(self_obj, str_or_url, kwargs.get("params"))
                headers = self_obj._prepare_headers(kwargs.get("headers"))
            except Exception:
                # Let aiohttp raise its own error for a URL / header it rejects.
                return await orig(self_obj, method, str_or_url, **kwargs)
            if session.ignores_host(url.host, url.port):
                with netguard.allowing():
                    return await orig(self_obj, method, str_or_url, **kwargs)
            boundary = _host_of(str(url))
            if _is_websocket_upgrade(headers):
                if not session.engine.executes_for_real("http", boundary):
                    raise StreamingReplayError(_WS_REPLAY_MSG)
                warnings.warn(_WS_LIVE_MSG, StreamingNotRecordedWarning, stacklevel=3)
                with netguard.allowing():
                    return await orig(self_obj, method, str_or_url, **kwargs)
            if self_obj.closed:
                raise RuntimeError("Session is closed")

            request = {
                "method": str(method).upper(),
                "url": str(url),
                "headers": _clean_headers(headers),
                **_request_body(self_obj, kwargs.get("data"), kwargs.get("json"), headers),
            }
            live: list[Any] = []

            async def executor() -> Any:
                # The status check is applied below to the rebuilt response instead,
                # so that a 4xx/5xx is recorded as a response (not as an exception)
                # and raises a real ClientResponseError on replay as well.
                resp = await orig(
                    self_obj, method, str_or_url, **{**kwargs, "raise_for_status": False}
                )
                if _is_event_stream(resp):
                    warnings.warn(_SSE_LIVE_MSG, StreamingNotRecordedWarning, stacklevel=2)
                    live.append(resp)
                    return Unrecorded()
                try:
                    body = await resp.read()
                    return _dump(resp, body, str(url))
                finally:
                    resp.release()

            recorded = await session.engine.aintercept(
                "http", request, boundary=boundary, executor=executor
            )
            if live:
                response = live[0]
            else:
                response = _build(aiohttp, self_obj, str(method).upper(), url, headers, recorded)
                _update_cookie_jar(self_obj, response)
            await _raise_for_status(self_obj, kwargs.get("raise_for_status"), response)
            return response

        client_session._request = _request  # type: ignore[method-assign]
        return [lambda: setattr(client_session, "_request", orig)]


# --------------------------------------------------------------------------- #
# Request capture
# --------------------------------------------------------------------------- #


def _resolve_url(self_obj: Any, str_or_url: Any, params: Any) -> Any:
    """The URL aiohttp will request: ``base_url`` joined, query parameters merged."""

    from yarl import URL

    build = getattr(self_obj, "_build_url", None)
    url = build(str_or_url) if build is not None else URL(str_or_url)
    if params:
        # aiohttp >= 3.10 appends ``params`` to the URL's own query; older versions
        # replaced same-named keys. Mirror whichever this yarl offers.
        extend = getattr(url, "extend_query", None)
        url = extend(params) if extend is not None else url.update_query(params)
    return url


def _is_websocket_upgrade(headers: Any) -> bool:
    try:
        return str(headers.get("Upgrade", "")).lower() == "websocket"
    except Exception:  # pragma: no cover - defensive
        return False


def _is_event_stream(resp: Any) -> bool:
    return str(resp.headers.get("Content-Type", "")).lower().startswith("text/event-stream")


def _request_body(self_obj: Any, data: Any, json_payload: Any, headers: Any) -> dict[str, Any]:
    """Capture the request body in the shared structured form.

    Bodies that cannot be read without consuming them (open files, async
    generators) are recorded as a type marker only; such requests then match on
    method, URL and headers.
    """

    if json_payload is not None:
        # aiohttp >= 3.14 can hold a bytes serializer; it wins there, as it does here.
        dumps: Any = getattr(self_obj, "_json_serialize_bytes", None)
        if dumps is None:
            dumps = getattr(self_obj, "_json_serialize", json.dumps)
        try:
            raw = dumps(json_payload)
        except Exception:
            return {"body_stream": type(json_payload).__name__}
        content = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        return _encode_body(content, "application/json")
    if data is None:
        return {}
    ctype = _content_type(headers)
    if isinstance(data, (bytes, bytearray, memoryview)):
        return _encode_body(bytes(data), ctype)
    if isinstance(data, str):
        return _encode_body(data.encode("utf-8"), ctype or "text/plain; charset=utf-8")
    fields = _form_fields(data)
    if fields is not None:
        # Same rule aiohttp applies: a file name, a part content type or any
        # non-text value (bytes, a file object) makes the form multipart.
        multipart = bool(getattr(data, "_is_multipart", False)) or any(
            options or not isinstance(value, (str, int, float)) for _, options, value in fields
        )
        if multipart:
            return {"multipart": [_multipart_part(*field) for field in fields]}
        pairs = [(name, str(value)) for name, _, value in fields]
        content = urlencode(pairs, doseq=True).encode("utf-8")
        return _encode_body(content, "application/x-www-form-urlencoded")
    value = getattr(data, "_value", None)  # aiohttp Bytes/String/Json payload objects
    if isinstance(value, (bytes, bytearray)):
        return _encode_body(bytes(value), ctype or str(getattr(data, "content_type", "")))
    return {"body_stream": type(data).__name__}


def _form_fields(data: Any) -> list[tuple[str, dict[str, str], Any]] | None:
    """Return ``(name, options, value)`` triples for form-like ``data``, else ``None``."""

    raw_fields = getattr(data, "_fields", None)
    if isinstance(raw_fields, list):  # aiohttp.FormData
        fields: list[tuple[str, dict[str, str], Any]] = []
        for entry in raw_fields:
            try:
                type_options, part_headers, value = entry
                options = {str(k): str(v) for k, v in dict(type_options).items()}
                ctype = dict(part_headers).get("Content-Type")
            except Exception:
                return None
            if ctype:
                options["content_type"] = str(ctype)
            fields.append((options.pop("name", ""), options, value))
        return fields
    if isinstance(data, Mapping):
        return [(str(k), {}, v) for k, v in data.items()]
    if isinstance(data, (list, tuple)) and all(
        isinstance(item, (list, tuple)) and len(item) == 2 for item in data
    ):
        return [(str(k), {}, v) for k, v in data]
    return None


def _multipart_part(name: str, options: dict[str, str], value: Any) -> dict[str, Any]:
    part: dict[str, Any] = {"name": name, **options}
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value)
        # Content hash rather than the bytes: enough to match on, and it keeps
        # uploaded files out of the request record.
        part["sha256"] = hashlib.sha256(bytes(value)).hexdigest()
        part["size"] = len(value)
    elif isinstance(value, (str, int, float)):
        part["value"] = str(value)
    else:
        part["stream"] = type(value).__name__
    return part


# --------------------------------------------------------------------------- #
# Response capture / reconstruction
# --------------------------------------------------------------------------- #


def _dump(resp: Any, body: bytes, request_url: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status_code": resp.status,
        "headers": _clean_response_headers(resp.headers),
        "reason": resp.reason or "",
        **_encode_body(body, _content_type(resp.headers)),
    }
    final_url = str(resp.url)
    if final_url != request_url:
        payload["url"] = final_url
    history = [{"status_code": hop.status, "url": str(hop.url)} for hop in resp.history]
    if history:
        payload["history"] = history
    return payload


class _NullStreamWriter:
    """Stand-in for the request's stream writer (aiohttp >= 3.14 reads its size)."""

    output_size = 0


def _construct(response_class: Any, method: str, url: Any, values: dict[str, Any]) -> Any:
    """Instantiate ``response_class`` across aiohttp versions.

    The constructor is keyword-only and has grown parameters over time, so pass the
    ones this version declares and ``None`` for any required one we do not know.
    """

    try:
        params = inspect.signature(response_class.__init__).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic response classes
        return response_class(method, url, **values)
    kwargs: dict[str, Any] = {}
    for name, param in params.items():
        if name in ("self", "method", "url") or param.kind is not param.KEYWORD_ONLY:
            continue
        if name in values:
            kwargs[name] = values[name]
        elif param.default is param.empty:
            kwargs[name] = None
    return response_class(method, url, **kwargs)


def _new_response(
    aiohttp_mod: Any,
    self_obj: Any,
    method: str,
    url: Any,
    request_headers: Any,
    *,
    status: int,
    reason: str,
    header_pairs: list[tuple[str, str]],
    body: bytes,
) -> Any:
    from aiohttp.client_proto import ResponseHandler
    from aiohttp.helpers import TimerNoop
    from aiohttp.streams import StreamReader
    from multidict import CIMultiDict, CIMultiDictProxy

    loop = asyncio.get_running_loop()
    proxy = CIMultiDictProxy(CIMultiDict(request_headers))
    try:
        request_info = aiohttp_mod.RequestInfo(url, method, proxy, url)
    except TypeError:  # pragma: no cover - aiohttp without real_url
        request_info = aiohttp_mod.RequestInfo(url, method, proxy)
    values = {
        "writer": None,
        "continue100": None,
        "timer": TimerNoop(),
        "request_info": request_info,
        "traces": [],
        "loop": loop,
        "session": self_obj,
        "stream_writer": _NullStreamWriter(),
    }
    response_class = getattr(self_obj, "_response_class", None) or aiohttp_mod.ClientResponse
    try:
        resp = _construct(response_class, method, url, values)
    except Exception as exc:
        raise RuntimeError(
            f"AgentTape's aiohttp adapter could not build a response object for "
            f"aiohttp {getattr(aiohttp_mod, '__version__', '?')} ({exc!r}). Upgrade "
            f"AgentTape, or wrap this call with @agenttape.tool to record it at a "
            f"higher level."
        ) from exc

    resp.version = aiohttp_mod.HttpVersion11
    resp.status = status
    resp.reason = reason
    resp._headers = CIMultiDictProxy(CIMultiDict(header_pairs))
    resp._raw_headers = tuple((k.encode("utf-8"), v.encode("utf-8")) for k, v in header_pairs)
    set_cookies = [v for k, v in header_pairs if k.lower() == "set-cookie"]
    if set_cookies:
        if hasattr(response_class, "_raw_cookie_headers"):  # aiohttp >= 3.12
            resp._raw_cookie_headers = tuple(set_cookies)
        else:  # pragma: no cover - older aiohttp
            for line in set_cookies:
                with contextlib.suppress(Exception):
                    resp.cookies.load(line)

    # A real StreamReader fed with the recorded bytes, so both ``await resp.read()``
    # and incremental reads of ``resp.content`` work exactly as on a live response.
    content = StreamReader(ResponseHandler(loop=loop), 2**16, loop=loop)
    if body:
        content.feed_data(body)
    content.feed_eof()
    resp.content = content
    return resp


def _build(
    aiohttp_mod: Any,
    self_obj: Any,
    method: str,
    url: Any,
    request_headers: Any,
    payload: dict[str, Any],
) -> Any:
    from yarl import URL

    final_url = URL(payload["url"]) if payload.get("url") else url
    resp = _new_response(
        aiohttp_mod,
        self_obj,
        method,
        final_url,
        request_headers,
        status=int(payload.get("status_code", 200)),
        reason=str(payload.get("reason") or ""),
        header_pairs=_expand_header_pairs(payload.get("headers", {})),
        body=_decode_body(payload),
    )
    history = []
    for hop in payload.get("history") or []:
        history.append(
            _new_response(
                aiohttp_mod,
                self_obj,
                method,
                URL(str(hop.get("url") or url)),
                request_headers,
                status=int(hop.get("status_code", 302)),
                reason="",
                header_pairs=[],
                body=b"",
            )
        )
    resp._history = tuple(history)
    return resp


def _update_cookie_jar(self_obj: Any, resp: Any) -> None:
    """Feed the response's cookies to the session jar, as a live request would."""

    try:
        jar = self_obj.cookie_jar
        raw = getattr(resp, "_raw_cookie_headers", None)
        update_from_headers = getattr(jar, "update_cookies_from_headers", None)
        if raw and update_from_headers is not None:
            update_from_headers(raw, resp.url)
        elif resp.cookies:
            jar.update_cookies(resp.cookies, resp.url)
    except Exception:  # redacted or malformed Set-Cookie must never break a replay
        pass


async def _raise_for_status(self_obj: Any, requested: Any, resp: Any) -> None:
    check = requested if requested is not None else getattr(self_obj, "_raise_for_status", None)
    if check is None:
        return
    if callable(check):
        await check(resp)
    elif check:
        resp.raise_for_status()
