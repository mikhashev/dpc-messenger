"""ADR-055 D7.1: TokenCountManager counts Ollama tokens with `tokenizers`, without importing torch."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from tokenizers import Tokenizer
from tokenizers.models import BPE
from tokenizers.pre_tokenizers import ByteLevel
from tokenizers.trainers import BpeTrainer

from dpc_client_core.managers.token_count_manager import TokenCountManager


@pytest.fixture(autouse=True)
def _isolate_hf_tokenizer_cache(monkeypatch):
    monkeypatch.setattr(TokenCountManager, "_hf_tokenizer_cache", {})


def _build_local_tokenizer_json(dest: Path) -> Path:
    """Create a deterministic BPE tokenizer.json covering ASCII + Cyrillic for offline tests."""
    tok = Tokenizer(BPE(unk_token="<unk>"))
    tok.pre_tokenizer = ByteLevel(add_prefix_space=False)
    trainer = BpeTrainer(vocab_size=512, special_tokens=["<unk>"])
    corpus = [
        "The quick brown fox jumps over the lazy dog. Hello world!",
        "Привет, мир! Проверка кириллицы и ёжика: раз два три четыре пять.",
    ]
    tok.train_from_iterator(corpus, trainer=trainer)
    tok.save(str(dest))
    return dest


def test_counting_tokens_never_imports_torch_or_transformers(tmp_path):
    """Fresh Python process: counting tokens must not pull in torch or transformers."""
    tok_file = _build_local_tokenizer_json(tmp_path / "tokenizer.json")
    script = f"""
import sys
import huggingface_hub
from dpc_client_core.managers.token_count_manager import TokenCountManager

TokenCountManager._hf_tokenizer_cache.clear()
huggingface_hub.hf_hub_download = lambda **kw: r"{str(tok_file)}"

mgr = TokenCountManager()
en_count = mgr.count_tokens("The quick brown fox jumps over the lazy dog.", "llama3.1:8b")
ru_count = mgr.count_tokens("Привет, мир! Кириллица и ёжик.", "qwen3:8b")
assert en_count > 0 and ru_count > 0
assert "torch" not in sys.modules, "torch was imported!"
assert "transformers" not in sys.modules, "transformers was imported!"
"""
    env = {"CUDA_VISIBLE_DEVICES": "-1", "HF_HUB_OFFLINE": "1", "PATH": sys.prefix}
    import os
    full_env = {**os.environ, **env}
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=30, env=full_env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


@pytest.mark.parametrize(
    "model,text",
    [
        ("llama3.1:8b", "The quick brown fox jumps over the lazy dog."),
        ("llama3.1:8b", "Привет, мир! Это проверка кириллицы, буквы ё и длинного предложения."),
        ("qwen3:8b", "The quick brown fox jumps over the lazy dog."),
        ("qwen3:8b", "Привет, мир! Это проверка кириллицы, буквы ё и длинного предложения."),
    ],
)
def test_token_counts_match_cached_transformers_autokenizer(monkeypatch, model, text):
    """For cached HF tokenizers, `tokenizers` produces the exact same token count as AutoTokenizer."""
    transformers = pytest.importorskip("transformers")
    huggingface_hub = pytest.importorskip("huggingface_hub")

    family = model.split(":")[0].lower()
    repo = next(
        hf_repo
        for prefix, hf_repo in TokenCountManager.OLLAMA_TOKENIZER_MAP.items()
        if family.startswith(prefix)
    )
    try:
        huggingface_hub.hf_hub_download(repo_id=repo, filename="tokenizer.json", local_files_only=True)
        expected = len(transformers.AutoTokenizer.from_pretrained(repo, local_files_only=True).encode(
            text, add_special_tokens=False
        ))
    except Exception as exc:
        pytest.skip(f"tokenizer {repo} not cached locally: {exc}")

    mgr = TokenCountManager()
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    got = mgr.count_tokens(text, model)
    assert got == expected


@pytest.mark.parametrize(
    "text",
    [
        "The quick brown fox jumps over the lazy dog.",
        "Привет, мир! Проверка кириллицы и ёжика.",
    ],
)
def test_token_counts_match_from_local_tokenizer_json_without_hf_cache(tmp_path, monkeypatch, text):
    """Deterministic parity check that runs even when ~/.cache/huggingface is empty."""
    import huggingface_hub

    tok_file = _build_local_tokenizer_json(tmp_path / "tokenizer.json")
    expected = len(Tokenizer.from_file(str(tok_file)).encode(text, add_special_tokens=False).ids)

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda **kw: str(tok_file))
    mgr = TokenCountManager()
    assert mgr.count_tokens(text, "llama3.1:8b") == expected
    assert mgr.count_tokens(text, "qwen3:8b") == expected
    assert mgr.count_tokens("", "qwen3:8b") == 0
    assert mgr.count_tokens("hello world!", "unknown-family:1b") == len("hello world!") // 4
