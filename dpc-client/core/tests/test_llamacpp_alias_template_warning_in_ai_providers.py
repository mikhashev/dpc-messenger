"""Tests for A-LLAMA-CPP-ALIAS-WHOSE-TEMPLATE-WAS-NOT-READ-SHOWS-NO-WARNING-IN-AI-PROVIDERS.

Covers:
1. Missing GGUF file -> `words: None`, `default: None`, error naming why it could not be read.
2. Corrupt/unreadable GGUF (bad magic, version 1, truncated header) -> `words: None`, `error`.
3. Valid GGUF without `tokenizer.chat_template` -> `words: None`, `error` ("no chat template").
4. Valid GGUF whose template names no effort words -> `words: None`, `error` ("names no effort words").
5. `llamacpp_server` alias with missing/empty `gguf_path` -> `words: None`, `error` ("no GGUF path").
6. Readable GGUF with effort guard + default (both `default('xhigh')` and `else 'high'` spellings)
   and guard without default -> exact `words` list and `default`, no `error`.
7. Non-local providers without `gguf_path` (e.g. `deepseek`) remain absent.
8. `gguf_effort_dictionary(path)` returns `(words, default)` or `None` cleanly without raising.
"""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Tuple

from dpc_client_core.managers.llama_server_supervisor import (
    gguf_chat_template,
    gguf_effort_dictionary,
)
from dpc_client_core.service import CoreService

QWEN38 = (
    "{%- if reasoning_effort not in ('xhigh', 'medium', 'low') %}"
    "{{ raise_exception('x') }}{% endif %}"
    "{%- set e = reasoning_effort | default('xhigh') %}"
)
QWEN4 = (
    "{%- set reasoning_effort = reasoning_effort | default(none) -%}"
    "{%- if reasoning_effort is not none and reasoning_effort not in ('xhigh', 'high', 'low', 'off') -%}"
    "{{- raise_exception('x') -}}{%- endif -%}"
    "{%- set effort = reasoning_effort if reasoning_effort is not none else 'high' -%}"
)
NO_DEFAULT = "{%- if reasoning_effort not in ('high', 'low') %}{{ raise_exception('x') }}{% endif %}"


def _pack_str(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack("<Q", len(raw)) + raw


def _write_gguf(
    path: Path,
    kvs: List[Tuple[str, int, Any]],
    *,
    version: int = 3,
) -> Path:
    chunks = [b"GGUF", struct.pack("<IQQ", version, 0, len(kvs))]
    for key, vtype, val in kvs:
        chunks.append(_pack_str(key))
        chunks.append(struct.pack("<I", vtype))
        if vtype == 8:
            chunks.append(_pack_str(val))
        elif vtype == 4:
            chunks.append(struct.pack("<I", int(val)))
        elif vtype == 9:
            et, items = val
            chunks.append(struct.pack("<IQ", et, len(items)))
            for item in items:
                if et == 8:
                    chunks.append(_pack_str(item))
                elif et == 4:
                    chunks.append(struct.pack("<I", int(item)))
                else:
                    raise AssertionError(f"unsupported array element type {et}")
        else:
            raise AssertionError(f"unsupported vtype {vtype}")
    path.write_bytes(b"".join(chunks))
    return path


def _effort_words(providers: List[dict]) -> dict:
    return CoreService._effort_words_by_alias(SimpleNamespace(), {"providers": providers})


def test_missing_gguf_returns_error_entry(tmp_path: Path):
    out = _effort_words(
        [{"alias": "local_qwen", "type": "llamacpp_server", "gguf_path": str(tmp_path / "missing.gguf")}]
    )
    assert out["local_qwen"]["words"] is None
    assert out["local_qwen"]["default"] is None
    assert "could not be read" in out["local_qwen"]["error"]


def test_bad_magic_old_version_and_truncated_gguf_return_error_entries(tmp_path: Path):
    bad_magic = tmp_path / "bad_magic.gguf"
    bad_magic.write_bytes(b"NOTG" + b"\x00" * 32)

    old_ver = _write_gguf(tmp_path / "v1.gguf", [], version=1)

    truncated = tmp_path / "truncated.gguf"
    truncated.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + _pack_str("general.name"))

    out = _effort_words(
        [
            {"alias": "bad_magic", "type": "llamacpp_server", "gguf_path": str(bad_magic)},
            {"alias": "old_ver", "type": "llamacpp_server", "gguf_path": str(old_ver)},
            {"alias": "truncated", "type": "llamacpp_server", "gguf_path": str(truncated)},
        ]
    )
    for alias in ("bad_magic", "old_ver", "truncated"):
        assert out[alias]["words"] is None
        assert out[alias]["default"] is None
        assert "could not be read" in out[alias]["error"]


def test_gguf_without_chat_template_returns_error_entry(tmp_path: Path):
    model = _write_gguf(
        tmp_path / "no_template.gguf",
        [
            ("general.name", 8, "plain-model"),
            ("llama.context_length", 4, 32768),
            ("tokenizer.ggml.tokens", 9, (8, ["<s>", "</s>"])),
            ("tokenizer.ggml.scores", 9, (4, [1, 2])),
        ],
    )
    assert gguf_chat_template(str(model)) is None
    out = _effort_words(
        [{"alias": "plain", "type": "llamacpp_server", "gguf_path": str(model)}]
    )
    assert out["plain"] == {
        "words": None,
        "default": None,
        "error": "the GGUF file contains no chat template",
    }


def test_gguf_template_without_effort_words_returns_error_entry(tmp_path: Path):
    model = _write_gguf(
        tmp_path / "no_effort.gguf",
        [("tokenizer.chat_template", 8, "{{ messages | last }}")],
    )
    out = _effort_words(
        [{"alias": "chatml", "type": "llamacpp_server", "gguf_path": str(model)}]
    )
    assert out["chatml"] == {
        "words": None,
        "default": None,
        "error": "the chat template names no effort words",
    }


def test_llamacpp_alias_without_gguf_path_returns_error_entry():
    out = _effort_words([{"alias": "no_path", "type": "llamacpp_server"}])
    assert out["no_path"] == {
        "words": None,
        "default": None,
        "error": "no GGUF path is set",
    }


def test_readable_gguf_returns_words_and_default_without_error(tmp_path: Path):
    m38 = _write_gguf(tmp_path / "q38.gguf", [("tokenizer.chat_template", 8, QWEN38)])
    m4 = _write_gguf(tmp_path / "q4.gguf", [("tokenizer.chat_template", 8, QWEN4)])
    mnd = _write_gguf(tmp_path / "nd.gguf", [("tokenizer.chat_template", 8, NO_DEFAULT)])

    out = _effort_words(
        [
            {"alias": "q38", "type": "llamacpp_server", "gguf_path": str(m38)},
            {"alias": "q4", "type": "llamacpp_server", "gguf_path": str(m4)},
            {"alias": "nd", "type": "llamacpp_server", "gguf_path": str(mnd)},
            {"alias": "ds", "type": "deepseek"},
        ]
    )
    assert out["q38"] == {"words": ["xhigh", "medium", "low"], "default": "xhigh"}
    assert out["q4"] == {"words": ["xhigh", "high", "low", "off"], "default": "high"}
    assert out["nd"] == {"words": ["high", "low"], "default": None}
    assert "ds" not in out


def test_gguf_effort_dictionary_preserves_none_fallback_for_provider_callers(tmp_path: Path):
    good = _write_gguf(tmp_path / "good.gguf", [("tokenizer.chat_template", 8, QWEN4)])
    plain = _write_gguf(tmp_path / "plain.gguf", [("general.name", 8, "x")])
    corrupt = tmp_path / "corrupt.gguf"
    corrupt.write_bytes(b"GGUF\x03\x00\x00\x00")

    assert gguf_effort_dictionary(str(good)) == (("xhigh", "high", "low", "off"), "high")
    assert gguf_effort_dictionary(str(plain)) is None
    assert gguf_effort_dictionary(str(corrupt)) is None
    assert gguf_effort_dictionary(str(tmp_path / "absent.gguf")) is None
