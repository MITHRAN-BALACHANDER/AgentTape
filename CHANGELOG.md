# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- **A multi-line string directly inside a list is no longer lost without PyYAML.**
  On the dependency-free path the stdlib parser measured a list item's block scalar
  from the wrong column, so the string came back empty and every item after it was
  dropped — a retrieval that returns a list of documents, or a list of multi-line
  inputs, replayed as `['']`. (With PyYAML installed the same cassette read fine.)
- **Control characters no longer make a cassette unreadable, or unwritable.** A
  recorded string containing NUL, ESC (ANSI colour codes in captured terminal
  output), DEL or another C0/C1 control was written verbatim: PyYAML then refused to
  load the whole file, a NEL came back as a space, a bare carriage return (a progress
  bar) was turned into a space or cut the value short, and a lone surrogate made the
  write itself fail with `UnicodeEncodeError`, losing the recording. Such strings are
  now written as a double-quoted scalar with escapes, which both parsers read back
  exactly — including when they are mapping keys.
- **Strings keep their exact value and type through YAML.** A string ending in a
  space lost it; `"3."`, `"1_000.5"` and `"0b101"` came back as numbers. They are now
  quoted. In the stdlib parser, an escaped quote followed by ` #` inside a
  double-quoted scalar is no longer cut off as a comment, a block-scalar line holding
  only a no-break (or other Unicode) space is no longer treated as blank, and every
  YAML double-quoted escape (`\x`, `\U`, `\e`, `\N`, …) is understood, so a
  hand-edited cassette means the same with or without PyYAML. A seeded randomized
  round-trip test now guards both paths.
- **Replay can no longer leak through `aiohttp`, `urllib3` or `httpx2`.** Only
  `httpx` and `requests` were intercepted, so a call made with any other HTTP stack
  was invisible: never recorded, and — worse — executed *for real* during replay, the
  silent side effect AgentTape exists to prevent. Three new always-on raw-HTTP
  adapters close that:
  - `aiohttp` (`ClientSession`), returning a genuine `ClientResponse` on replay, with
    redirects (`.history`), cookies and `raise_for_status` behaving as on a live call;
  - `urllib3` (`HTTPConnectionPool.urlopen`), which covers libraries that drive
    urllib3 directly — botocore/boto3, the Pinecone and Elasticsearch clients;
  - `httpx2`, httpx's successor package and the OpenAI SDK's default transport from
    3.x. With that SDK, calls that bypass the `create` patch (such as
    `chat.completions.parse`) were going out live in replay.

  An unrecorded request through any of them now raises `UnmatchedInteractionError`
  in replay, like every other boundary.
- **`pip install "agenttape[all]"` now installs what the docs promise.** The README
  and the installation guide advertised an `all` extra that `pyproject.toml` never
  declared, so pip warned about an unknown extra and installed only the
  dependency-free core. `all` now pulls in every extra AgentTape has a code path
  for: the adapters (`openai`, `http` for httpx/requests, `langgraph`) and the
  optional enhancements (`yaml`, `numpy`). The framework convenience extras
  (`langchain`, `llamaindex`, `crewai`, `autogen`, `mcp`) and `otel` stay opt-in.
- **Documentation links point at the live docs site** (`https://agenttape.mithran.app/`):
  the README's documentation table, the PyPI `Documentation` URL and the MkDocs
  `site_url`, so canonical links and the sitemap no longer name the old `github.io`
  address (which now only redirects).
- The installation guide lists Python 3.14 as supported, matching the CI matrix and
  the PyPI classifiers; the README example and the `agenttape init` scaffold use the
  same model name as the rest of the docs.
- **Date/timestamp-shaped strings no longer mutate into `datetime` objects on
  replay.** The YAML emitter left strings like `"2026-06-17"` unquoted, and PyYAML's
  loader (its YAML-1.1 resolver) then read them back as `datetime.date` — while the
  dependency-free stdlib parser kept them as `str`. The same cassette therefore
  replayed different *types* depending on whether PyYAML was installed. The emitter
  now quotes any date/datetime/sexagesimal/hex/underscore-grouped scalar, and the
  PyYAML read path uses a loader with the implicit timestamp resolver removed, so
  scalars stay strings unless explicitly typed on both paths.
- **Duplicate `application/x-www-form-urlencoded` keys are preserved.** Form bodies
  were captured as `dict(parse_qsl(...))`, collapsing repeated fields
  (`scope=read&scope=write` → only `write`) at both record and replay. Repeats are
  now kept as a list value, so the body round-trips losslessly while denylisted form
  fields still expose their key to redaction.
- **JSON HTTP bodies replay byte-for-byte when it matters.** Structured capture
  re-serialises JSON (different whitespace/number formatting than the wire), breaking
  consumers that read the raw body (signature/ETag checks). A verbatim `raw_b64` copy
  is now stored *only* when re-serialisation would differ; the redactor drops it the
  moment it scrubs anything from that body, so secrets never survive in the verbatim
  copy, and matching ignores it entirely.
- **Multiple response headers (notably `Set-Cookie`) survive replay.** Response
  headers were collapsed with `dict(headers)`, comma-joining repeated names — fatal
  for `Set-Cookie`, which must never be joined. Repeated headers are now recorded as
  a list and re-expanded into separate header lines; `requests` replay also rebuilds
  `response.cookies` from the recorded `Set-Cookie` lines.
- **Volatile query parameters in a URL no longer break matching.** Canonicalization
  parses `url` fields and drops volatile query params (`?timestamp=`, `?nonce=`,
  presigned-URL signatures) by name, so a cache-buster or request signature in the
  query string no longer raises `UnmatchedInteractionError` on replay. Plain
  `exact`-matched URLs are left byte-identical.
- **Streaming over the raw httpx fallback can no longer silently hit the network in
  replay.** A `client.stream(...)` / `stream=True` send during offline replay now
  raises `StreamingReplayError` (and only passes through, with a warning, when the
  boundary would genuinely execute) — the same guarantee the OpenAI adapter already
  enforced for token streams.
- **Replayed SDK exceptions keep their `.response`/`.body` shape**, not just simple
  scalar attributes, so `except RateLimitError as e: e.body["error"]["code"]` /
  `e.response.headers["retry-after"]` keep working offline.
- **The `AgentTape` callback no longer double-records.** When a transport adapter
  (OpenAI / httpx) already captured a call, the observational callback detects the
  engine's recording grew during the boundary and skips re-recording it, so the same
  LLM/tool call no longer lands in the cassette twice (doubling token/cost metrics).
- **A frozen `datetime.now()` returns the recorder's *local* wall clock**, matching
  real `now()` semantics, and stores the recorder's UTC offset so it reproduces
  identically on any machine (it previously returned UTC made naive, shifting
  timestamps embedded in prompts by the local offset).
- **The OpenAI adapter fails loudly if the SDK's resource layout changes** (no
  patchable `create`), instead of silently leaving calls unrecorded.
- **Missing asset files fail loudly on replay.** `read_cassette` now raises
  `CassetteCorruptError` when a referenced asset sidecar file is absent, rather than
  silently replaying the 64-char preview as if it were the full payload (tooling that
  only inspects a cassette keeps the lenient preview fallback).
- **A corrupt interaction (neither `response` nor `error`) is rejected** at load
  instead of silently replaying `None`.
- `final_output` (and the `agenttape_cassette` snapshot helper) skips raw `http`
  fallback envelopes when an agent-level response exists, so the reported final
  output is the agent's result rather than a `{status_code, headers, …}` dict.
- The HTTP fallback boundary now includes scheme + port, so the same host on
  different ports/schemes no longer collides; `@tool` argument capture and generic
  object responses are reduced to a JSON-able form via `model_dump(mode="json")`.
- **HTTP replay no longer corrupts compressed responses.** The raw httpx/requests
  fallback recorded the *decoded* body but kept the wire headers, so a
  `Content-Encoding: gzip` (or br/deflate) response was reconstructed with a gzip
  header over already-decompressed bytes — httpx raised `DecodingError` at
  construction, breaking both replay *and* recording (the fallback rewraps the
  response even when nested under the OpenAI adapter). `Content-Encoding`,
  `Content-Length` and `Transfer-Encoding` are now dropped from the recorded
  response so the framework reconstructs the body faithfully.
- **`time.monotonic` / `monotonic_ns` are no longer frozen.** Like `perf_counter`
  they are duration clocks that schedulers depend on; freezing `monotonic` made
  `await asyncio.sleep(...)` (and any monotonic-based timeout) wait forever under a
  recorded session, because asyncio derives its timer deadlines from it. Only the
  wall clock (`time.time` / `datetime`) is pinned now.
- **Binary tool/boundary results are preserved.** `_to_jsonable` lossily decoded
  `bytes` to a UTF-8 string with replacement characters, silently corrupting images,
  files and other binary payloads; bytes now round-trip losslessly via the assets
  sidecar. `datetime`/`date`/`Decimal`/`UUID`/`Enum`/`set` convert to a faithful,
  stable form (an `Enum` previously collapsed to `{}`), and cyclic object graphs are
  broken with a `"<cycle>"` placeholder instead of overflowing the stack.
- **Secrets in raw HTTP request/response *bodies* are now redacted.** JSON and
  form-urlencoded bodies are captured structurally, so the denylist sees nested keys
  (`password` in a login POST, `access_token` in a token response) instead of an
  opaque string the regex rules missed. Redacted bodies still replay, because the
  match key is computed pre-redaction.
- **Multipart uploads (file / audio endpoints) match on replay.** The random
  multipart boundary in the body and `Content-Type` is normalised to a fixed token,
  so repeated uploads resolve to the recording instead of raising
  `UnmatchedInteractionError`.
- **YAML round-trip is lossless for awkward multiline strings.** The stdlib emitter
  lost the extra newlines of a string ending in `\n\n+` and corrupted a block whose
  first line was indented; such strings now use a double-quoted scalar, and the
  block reader dedents by the least-indented line so interior/leading spaces survive.
- **Reconstructed HTTP responses carry the fields callers expect.** httpx responses
  restore `reason_phrase` / `http_version` and set `.elapsed` (which otherwise
  raises on access); requests responses set `.encoding`, `.raw`, `.elapsed` and
  `.history`.
- **Replayed SDK exceptions keep their simple attributes** (`status_code`, `code`,
  `retry_after`, …), so `except RateLimitError as e: e.status_code` works offline.
- **The active-session lookup is a `ContextVar`, not a thread-local.** Two cassettes
  opened concurrently in one event loop (`asyncio.gather`) no longer corrupt a shared
  stack and route interceptions to the wrong cassette.
- OpenAI responses are dumped with `model_dump(mode="json")` so enums/datetimes are
  recorded in their faithful JSON form and re-validate on replay; the `embeddings`
  endpoint is now intercepted alongside `chat.completions` and `responses`.
- `agenttape validate` scans externalized asset files (not just the cassette body)
  for leaked secrets, and `agenttape rm` also removes the derived cassette's assets
  sidecar.
- `pytest --cov=agenttape` now measures the engine correctly (90%+, matching CI's
  `coverage run`). The package `__init__` and the pytest entry-point plugin defer
  their heavy imports (PEP 562 lazy loading) so the engine no longer loads — and
  goes unmeasured — at plugin-registration time, before pytest-cov starts.
- `AgentTape` callback now records the real prompt / tool input / retriever query
  on the interaction (correlated by `run_id` from the matching `on_*_start`),
  instead of a `<via-callback>` placeholder.
- LangGraph adapter no longer wraps `Pregel.stream`: a streamed generator cannot be
  captured as a single deterministic `memory_write` without exhausting the caller's
  stream. `.invoke` is still checkpointed; LLM/tool calls inside `.stream` continue
  to record/replay through the transport adapters.

### Removed

- Unused event constants and the `EVENTS` / `EVENT_TO_KIND` tables from
  `agenttape.events` (only the five events the callback actually emits remain).

### Changed

- **Calls through `aiohttp`, `urllib3` and `httpx2` are now recorded — and required
  in replay.** This is the fix above seen from an existing project: a cassette
  recorded before this release does not contain those calls, so replaying it now
  raises `UnmatchedInteractionError` where it used to hit the real service unnoticed.
  Re-record the cassette to capture them, or list the host in `ignore_hosts` if the
  traffic is not part of the agent's behaviour (telemetry, a local service). Calls
  made *inside* an already-recorded boundary — a `@agenttape.tool`, an SDK adapter,
  `requests` on top of urllib3 — are unaffected: the outer boundary still owns them.
- Bumped optional/dev/docs dependency floors to current stable major lines while
  preserving Python 3.10–3.13 support: `openai>=1.66` (matches `responses.create`),
  `langgraph>=1.0`, `langchain-core>=0.3`, `llama-index-core>=0.12`, `crewai>=1.0`,
  `pyautogen>=0.9`, `mcp>=1.9`, `httpx>=0.27`, `requests>=2.32.4` (security),
  `numpy>=1.26`, `opentelemetry-sdk>=1.30`, `pytest>=8.0`, `pytest-cov>=5.0`,
  `ruff>=0.6`, `mypy>=1.11`, `types-PyYAML>=6.0.12`, `mkdocs-material>=9.5`,
  `mkdocstrings[python]>=0.26`, `PyYAML>=6.0.1`.

### Added

- **`ignore_hosts`** (`agenttape.toml`, `use_cassette(ignore_hosts=...)` and the pytest
  marker): hosts AgentTape leaves alone. The HTTP adapters pass their requests
  straight through — never recorded, never matched — so a telemetry exporter or a
  service running beside the tests neither bloats the cassette nor fails replay.
  Patterns are a host or IP with an optional port: `api.example.com`,
  `*.example.com`, `localhost:5432`, `[::1]:8080`.
- **`block_network`** strict mode (same three places) and `NetworkBlockedError`.
  While a session is replaying, any outbound TCP connection that no adapter
  intercepted — a raw socket, a database driver, `urllib.request` — raises instead of
  reaching the network, unless it belongs to a `live` boundary or goes to an ignored
  host. Opt-in, because replay tests often talk to a local database, and it never
  interferes with a recording. It guards Python sockets; it is defence in depth, not
  a sandbox (it cannot see connections made in C, such as gRPC's core or `uvloop`).
- `aiohttp` and `httpx2` extras; `all` now includes them.
- For adapter authors: `Engine.nested()` (an outer boundary is executing for real, so
  step aside), `agenttape.netguard.allowing()` (a deliberate pass-through), and
  `agenttape.engine.Unrecorded` (return a live value, such as an open event stream,
  without recording it).
- Python 3.14 to the CI test matrix and the PyPI classifiers.

## [0.1.0] - 2026-06-16

### Added

- Core interception engine: record / replay of LLM, tool, retrieval, memory and
  raw HTTP boundaries into ordered cassettes.
- Cassette format (YAML default, JSON supported) with assets sidecar for large
  payloads referenced by content hash. Pure-stdlib YAML reader/writer with
  optional PyYAML acceleration.
- Cassette modes: `none`, `once`, `new_episodes`, `all`, `record`.
- Request canonicalization + sha256 match keys; pluggable matchers (`exact`,
  `ignore_volatile`, `ordered`, `custom`).
- Mixed / partial replay (`live` / `frozen` sets) with side-effect guardrail and
  record-back into a derived cassette.
- Determinism freeze layer: clock, RNG, UUID freeze; env snapshot + drift warning.
- Record-time redaction of secrets/PII (denylist + regex rules + header redaction).
- Public API: `record` / `replay` decorators, `use_cassette` context manager, and
  an `AgentTape` callback/hook object.
- OpenAI adapter (chat + responses + tool calling) and an always-on
  `httpx` / `requests` fallback. LangGraph adapter and a documented extension
  interface for the rest.
- CLI: `init`, `record`, `replay`, `inspect`, `timeline`, `diff`, `redact`,
  `validate`, `export` (json/otel), `view`, `rm`.
- Diff engine: run / prompt / state-memory / output diffs (CLI + importable).
- `pytest-agenttape` plugin: marker, fixture, offline-by-default mode, record
  flag, mode flag, mismatch diffs, snapshot assertions.
- Self-contained static HTML viewer (single + two-cassette diff), no server.

[Unreleased]: https://github.com/MITHRAN-BALACHANDER/AgentTape/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/MITHRAN-BALACHANDER/AgentTape/releases/tag/v0.1.0
