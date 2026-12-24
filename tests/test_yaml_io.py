"""Tests for the stdlib YAML subset reader/writer (both PyYAML and stdlib paths)."""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def _reload_yaml(monkeypatch: pytest.MonkeyPatch, force_stdlib: bool) -> Any:
    if force_stdlib:
        monkeypatch.setenv("AGENTTAPE_FORCE_STDLIB_YAML", "1")
    else:
        monkeypatch.delenv("AGENTTAPE_FORCE_STDLIB_YAML", raising=False)
    import agenttape.yaml_io as y

    return importlib.reload(y)


SAMPLE: dict[str, Any] = {
    "version": "1",
    "string": "plain",
    "quoted": "has: colon # and hash",
    "empty_str": "",
    "multiline": "line1\nline2\nline3",
    "trailing_nl": "ends with newline\n",
    "int": 42,
    "neg": -7,
    "float": 3.14,
    "bool_t": True,
    "bool_f": False,
    "none": None,
    "ambiguous": "123",
    "ambiguous_bool": "true",
    "list": [1, "two", True, None, {"k": "v"}],
    "nested": {"a": {"b": {"c": [1, 2, 3]}}},
    "empty_dict": {},
    "empty_list": [],
}


@pytest.mark.parametrize("force_stdlib", [True, False])
def test_roundtrip(monkeypatch: pytest.MonkeyPatch, force_stdlib: bool) -> None:
    y = _reload_yaml(monkeypatch, force_stdlib)
    text = y.dump(SAMPLE)
    back = y.load(text)
    assert back == SAMPLE
    assert y.using_pyyaml() is (not force_stdlib and _pyyaml_installed())


def test_stdlib_preserves_string_types(monkeypatch: pytest.MonkeyPatch) -> None:
    y = _reload_yaml(monkeypatch, True)
    data = {"a": "123", "b": "true", "c": "null", "d": "3.5"}
    back = y.load(y.dump(data))
    assert back == data
    assert all(isinstance(v, str) for v in back.values())


def test_stdlib_block_scalar(monkeypatch: pytest.MonkeyPatch) -> None:
    y = _reload_yaml(monkeypatch, True)
    text = y.dump({"body": "a\nb\n  indented\nc"})
    assert "|-" in text
    assert y.load(text)["body"] == "a\nb\n  indented\nc"


_TRICKY_STRINGS = [
    "a\n\n",  # two trailing newlines — lost under the old clip-only emitter
    "l1\nl2\n\n\n",  # three trailing newlines
    "ends with newline\n",  # single trailing newline (clip)
    "plain\nmultiline",
    "  leading space\nb",  # leading-space first line — corrupted before the fix
    "a\n  indented\nc",  # interior leading space
    "trailing space  \nb",  # trailing whitespace on a content line
    "tab\there\nx",
    "carriage\r\nreturn",  # CRLF
    "a\n\nb",  # interior blank line
    "unicode éñ\nsecond",
    "code:\n    def f():\n        return 1\n",
]


@pytest.mark.parametrize("force_stdlib", [True, False])
@pytest.mark.parametrize("value", _TRICKY_STRINGS)
def test_tricky_string_roundtrip(
    monkeypatch: pytest.MonkeyPatch, force_stdlib: bool, value: str
) -> None:
    """Multiline strings (trailing newlines, leading spaces, CRLF) round-trip exactly.

    Both the stdlib emitter/parser and the PyYAML reader must agree byte-for-byte —
    AgentTape's core promise (invariant #3) is deterministic, lossless cassettes.
    """

    y = _reload_yaml(monkeypatch, force_stdlib)
    assert y.load(y.dump({"k": value}))["k"] == value


def test_stdlib_flow_collections(monkeypatch: pytest.MonkeyPatch) -> None:
    y = _reload_yaml(monkeypatch, True)
    assert y.load("a: [1, 2, 3]") == {"a": [1, 2, 3]}
    assert y.load("m: {x: 1, y: two}") == {"m": {"x": 1, "y": "two"}}


def test_stdlib_comments_and_blanks(monkeypatch: pytest.MonkeyPatch) -> None:
    y = _reload_yaml(monkeypatch, True)
    text = "# leading comment\nkey: value  # inline\n\nother: 2\n"
    assert y.load(text) == {"key": "value", "other": 2}


def test_empty_document(monkeypatch: pytest.MonkeyPatch) -> None:
    y = _reload_yaml(monkeypatch, True)
    assert y.load("") is None
    assert y.load("\n\n") is None


def _pyyaml_installed() -> bool:
    try:
        import yaml  # noqa: F401
    except Exception:
        return False
    return True


# Strings a YAML stream cannot carry verbatim, or that a reader silently rewrites.
# Each of these used to make a cassette unreadable, unwritable, or different on load —
# and differently depending on whether PyYAML was installed.
AWKWARD: list[str] = [
    "a\x00b",  # NUL: PyYAML refused the whole file
    "\x1b[31mred\x1b[0m",  # ANSI colour codes, as in captured terminal output
    "a\x7fb",
    "a\x85b",  # NEL: read back as a space
    "a\x9bb",
    "10%\r50%\r100%",  # a progress bar: a bare CR is a line break to YAML
    "a\u2028b",
    "a\u2029b",
    "a\ufffeb",
    "a\ud83db",  # a lone surrogate cannot be encoded as UTF-8 at all
    "trailing space ",  # plain scalars lose surrounding whitespace
    "3.",  # ...and these four were read back as numbers
    "1_000.5",
    "0b101",
    "0x_1f",
    'say "hi" # not a comment\n\n',  # an escaped quote, then what looks like a comment
    "\xa0\nline above holds only a no-break space",
    "x\x0by\nz\x0cw\n",
]


@pytest.mark.parametrize("force_stdlib", [True, False])
@pytest.mark.parametrize("value", AWKWARD)
def test_awkward_strings_roundtrip(
    monkeypatch: pytest.MonkeyPatch, force_stdlib: bool, value: str
) -> None:
    y = _reload_yaml(monkeypatch, force_stdlib)
    obj = {"value": value, "items": [value, {"nested": value}], "key " + value: "x"}
    text = y.dump(obj)
    text.encode("utf-8")  # the cassette must be writable to disk
    assert y.load(text) == obj


@pytest.mark.parametrize("force_stdlib", [True, False])
def test_multiline_strings_as_list_items(
    monkeypatch: pytest.MonkeyPatch, force_stdlib: bool
) -> None:
    """A multi-line string directly inside a list (a retrieved document, say).

    The stdlib parser used to return it empty and drop every item after it.
    """

    y = _reload_yaml(monkeypatch, force_stdlib)
    for obj in (
        {"docs": ["one line", "first\nsecond", "para one\n\npara two", "ends\n"], "after": 1},
        ["top\nlevel", "next"],
        [["in\nner", "y"], "z"],
        {"a": [{"b": ["x\ny"]}], "c": 1},
    ):
        assert y.load(y.dump(obj)) == obj


@pytest.mark.parametrize("force_stdlib", [True, False])
def test_randomized_string_roundtrip(monkeypatch: pytest.MonkeyPatch, force_stdlib: bool) -> None:
    """Seeded, so it is deterministic: any string must survive both YAML paths."""

    import random

    y = _reload_yaml(monkeypatch, force_stdlib)
    pool = [
        *"ab z:#-'\"\\{}[],&*!|>%@`?=~.0123",
        *["\n", "\t", "\r", "\x00", "\x07", "\x0b", "\x0c", "\x1b", "\x1c", "\x7f", "\x85"],
        *["\x9b", "\xa0", "\u2028", "\u2029", "\ufeff", "\ufffe", "\ud83d", "\U0001f600"],
        *["é", "日", "  ", "\n\n", " \n"],
    ]
    rng = random.Random(20261224)
    for _ in range(1500):
        value = "".join(rng.choice(pool) for _ in range(rng.randint(0, 10)))
        obj = {"value": value, "items": [value, {"nested": value}], "key" + value: "x"}
        text = y.dump(obj)
        text.encode("utf-8")
        assert y.load(text) == obj, repr(value)


def test_stdlib_reads_every_double_quoted_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hand-edited cassette must mean the same with or without PyYAML."""

    y = _reload_yaml(monkeypatch, True)
    text = 'v: "\\x41\\u0042\\U00000043 \\e\\a\\v\\N\\_\\L\\P \\"q\\" # kept"\n"k\\"\\t": 1\n'
    expected = {"v": 'ABC \x1b\a\v\x85\xa0\u2028\u2029 "q" # kept', 'k"\t': 1}
    assert y.load(text) == expected
    pytest.importorskip("yaml")
    assert _reload_yaml(monkeypatch, False).load(text) == expected  # PyYAML agrees


@pytest.mark.parametrize("force_stdlib", [True, False])
def test_cassette_with_awkward_tool_output_replays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, force_stdlib: bool
) -> None:
    _reload_yaml(monkeypatch, force_stdlib)
    from agenttape import retrieval, use_cassette

    docs = ["# Title\n\nFirst paragraph.\n", "\x1b[32mok\x1b[0m\r\n", "plain", "ends with space "]
    calls = {"n": 0}

    @retrieval
    def search(query: str) -> list[str]:
        calls["n"] += 1
        return list(docs)

    with use_cassette("awkward", mode="record", cassette_dir=tmp_path):
        assert search("q") == docs
    with use_cassette("awkward", mode="none", cassette_dir=tmp_path):
        assert search("q") == docs
    assert calls["n"] == 1
