---
title: Recording APIs
---

# Recording APIs

**Agents talk to LLM providers and third-party services over HTTP. AgentTape captures those calls three ways — pick the one that fits.**

---

## Three interception layers

```mermaid
flowchart TD
    Call[Your code makes a call] --> Q{Is there a<br/>dedicated adapter?}
    Q -->|"yes (e.g. OpenAI)"| A[SDK adapter<br/>rich semantics, rehydrated objects]
    Q -->|no, but it speaks HTTP| B[Raw HTTP fallback<br/>always on]
    Q -->|"want a clean named boundary"| C["@agenttape.tool wrapper"]
```

| Layer | Captures | When it applies |
| --- | --- | --- |
| **SDK adapter** | Model, messages, token usage; rehydrates into real SDK objects | The SDK has a dedicated adapter (OpenAI today) |
| **Raw HTTP fallback** | Method, URL, headers, body, status | Any call through `httpx`, `httpx2`, `requests`, `urllib3` or `aiohttp` |
| **`@agenttape.tool`** | Whatever your function returns | You want a semantic, named boundary |

---

## Layer 1 — Dedicated SDK adapters

If the matching extra is installed, AgentTape intercepts the SDK **automatically**. No code changes — just wrap your code in a session.

```python
import agenttape
from openai import OpenAI

with agenttape.use_cassette("api_test", mode="record"):
    client = OpenAI()
    client.chat.completions.create(
        model="gpt-5.5",
        messages=[{"role": "user", "content": "Hello"}],
    )
```

The OpenAI adapter covers `chat.completions.create`, `responses.create`, and `embeddings.create` (sync **and** async). It records token `usage`, and on replay rehydrates the recorded data back into a real `ChatCompletion` object — so `resp.choices[0].message.content` works offline, even without `openai` installed.

!!! tip "Prefer adapters when one exists"
    A dedicated adapter captures semantic metadata (model, usage) that a generic HTTP capture would miss, and gives you back real SDK objects. Install it with `pip install "agenttape[openai]"`.

---

## Layer 2 — The raw HTTP fallback (always on)

Any SDK built on a mainstream Python HTTP stack is captured automatically, even with no dedicated adapter. These fallback adapters are always active whenever the library is importable — you don't install or enable anything.

| Stack | What it catches |
| --- | --- |
| `httpx` | Most modern SDKs, sync and async |
| `httpx2` | httpx's successor package — the OpenAI SDK's default transport from 3.x |
| `requests` | The classic sync client and everything layered on it |
| `urllib3` | Libraries that drive urllib3 directly (botocore/boto3, the Pinecone and Elasticsearch clients, …) |
| `aiohttp` | Async clients built on `aiohttp.ClientSession` |

That breadth is what makes replay **fail closed**: a request through any of these with no recording raises [`UnmatchedInteractionError`](debugging.md) instead of quietly reaching the real service.

```python
import agenttape
import httpx

with agenttape.use_cassette("github", mode="record"):
    r = httpx.get("https://api.github.com/users/octocat")
    print(r.json()["name"])   # replays offline next time
```

How HTTP matching works:

- The request is matched on **method + URL + body + non-volatile headers**.
- Secret and volatile headers (`Authorization`, `Cookie`, `User-Agent`, `Date`, request IDs, …) are **dropped from the recording** — so they neither leak to disk nor destabilize matching.
- JSON and form bodies are captured **structurally** (not as one opaque blob), so [redaction](redaction.md) can see nested secrets and matching survives key reordering.

!!! note "Why some response headers disappear"
    The recorded body is the *decoded* payload. Transport headers describing the wire encoding (`Content-Encoding`, `Content-Length`, `Transfer-Encoding`) are dropped from the recorded response — keeping them would make the client try to gunzip an already-decompressed body on replay.

!!! warning "What the fallback can't record"
    A WebSocket or an open-ended event stream (`text/event-stream`) can't be captured as one deterministic response. While recording they run live with a `StreamingNotRecordedWarning` and are left out of the cassette; in offline replay they raise rather than connect. Wrap the code that uses them with [`@agenttape.tool`](tools.md) to record the *result* instead.

### Leaving a host alone: `ignore_hosts`

Some traffic isn't part of your agent's behaviour — a telemetry exporter, a metrics endpoint, a service running next to your tests. Recording it bloats the cassette, and in replay it would fail as unmatched. List those hosts and AgentTape steps aside: their requests go straight to the real library, **never recorded and never matched**.

```toml title="agenttape.toml"
ignore_hosts = ["telemetry.example.com", "*.internal.example.com", "localhost:8126"]
```

```python
with agenttape.use_cassette("run", ignore_hosts=["telemetry.example.com"]):
    ...
```

A pattern is a host name or IP, optionally with a port: `api.example.com` (any port), `*.example.com` (wildcard), `localhost:5432` (that port only), `[::1]:8080` (IPv6 needs brackets with a port).

!!! warning "Ignored hosts are reached for real — in replay too"
    That's the point of the option, but it means a test that uses it is no longer fully offline. For a CI run with no network at all, switch the exporter off instead.

---

## Layer 3 — Wrap it as a tool

When you want a clean, named, semantic boundary — or you're calling something that isn't plain HTTP — wrap the call in a function and decorate it.

```python
import agenttape
import requests

@agenttape.tool
def get_github_user(username: str) -> dict:
    resp = requests.get(f"https://api.github.com/users/{username}")
    resp.raise_for_status()
    return resp.json()
```

During recording the request runs for real. During replay, `get_github_user` returns the saved dict and the network is never touched. The cassette shows a tidy `tool: get_github_user` interaction instead of a raw HTTP entry. See [Tools](tools.md).

---

## Which layer should I use?

!!! tip "Rule of thumb"
    - **LLM provider with an adapter** → let the adapter handle it (install the extra).
    - **Some other REST API your agent hits directly** → the raw HTTP fallback already captures it; do nothing.
    - **You want a readable, named boundary or domain-level mocking** → wrap it with `@agenttape.tool`.

---

## FAQ

??? question "Do I need `agenttape[openai]` if I only use httpx?"
    No. The raw HTTP fallback captures the traffic regardless. But for OpenAI specifically, the dedicated adapter gives you token usage and real SDK objects, so it's worth installing.

??? question "The same OpenAI call is captured by both the adapter and httpx — do I get duplicate entries?"
    No. The engine has a re-entrancy guard: while the OpenAI adapter's call executes, the nested httpx call passes through instead of being recorded again. The outermost boundary is the one captured.

??? question "Can I record an API that uses raw sockets / a custom transport?"
    The HTTP fallback covers `httpx`, `httpx2`, `requests`, `urllib3` and `aiohttp`. For anything else — gRPC, a database driver, the standard library's `urllib.request` — wrap the call with `@agenttape.tool`, or write a [custom adapter](adapters.md). To be sure nothing slips past in replay, turn on [`block_network`](working-offline.md#strict-mode-block_network).

??? question "I upgraded and now replay raises `UnmatchedInteractionError` for an HTTP call that used to work"
    That call goes through a stack AgentTape didn't intercept before (`aiohttp`, `urllib3` or `httpx2`), so it was never recorded — and during replay it was silently hitting the real service. Re-record the cassette to capture it, or add the host to `ignore_hosts` if it isn't part of the agent's behaviour.

---

## Summary

- Three layers: dedicated SDK adapters, the always-on raw HTTP fallback, and `@agenttape.tool`.
- Adapters capture rich semantics and rehydrate SDK objects; install the extra to use them.
- The raw HTTP fallback captures any `httpx`, `httpx2`, `requests`, `urllib3` or `aiohttp` call, dropping secret/volatile headers — and fails closed in replay.
- `ignore_hosts` exempts traffic that isn't part of the agent (telemetry, a local service).
- Wrap a call as a tool when you want a clean, named, domain-level boundary.

[Next: Recording Databases →](recording-databases.md){ .md-button .md-button--primary }
