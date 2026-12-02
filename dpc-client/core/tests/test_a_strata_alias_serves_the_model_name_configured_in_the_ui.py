"""Tests that a Strata alias's configured `model` is propagated into the
generated start config's `model_name` and triggers a restart on reload."""

import json
from pathlib import Path

import pytest

from dpc_client_core.managers import local_engine_pin_fetcher as base_mod
from dpc_client_core.managers.strata_supervisor import SMOKE_TOOL, StrataSupervisor
from dpc_client_core.providers import strata_provider as strata_provider_mod
from dpc_client_core.providers.strata_provider import StrataProvider


BASE_MODEL_NAME = "qwen3.8-flash-next-iq3_xxs"
ALIAS_MODEL_NAME = "qwen3.8-flash-next-iq3_xxs-looped"


def _install(tmp_path: Path, model_name: str = BASE_MODEL_NAME) -> Path:
    root = tmp_path / "strata"
    (root / "serve").mkdir(parents=True)
    (root / "serve" / "server.py").write_text("# launcher\n", encoding="utf-8")
    (root / "engine").mkdir()
    (root / "engine" / "strata.exe").write_text("", encoding="utf-8")
    for rel in (".venv/Scripts/python.exe", ".venv/bin/python"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")
    tok = root / "tokenizer"
    tok.mkdir()
    (tok / "chat_template.jinja").write_text(
        "{%- if reasoning_effort not in ('xhigh', 'medium', 'low') %}{{ raise_exception('x') }}{% endif %}",
        encoding="utf-8",
    )
    base = {
        "exe": str(root / "engine" / "strata.exe"),
        "args": ["--pack", "D:/packs/iq3_xxs", "--conversation-cache-mib", "4096"],
        "cwd": str(root),
        "tokenizer": str(tok),
        "model_name": model_name,
        "log": str(root / "strata-base.log"),
        "port": 8080,
    }
    (root / "strata-base.json").write_text(json.dumps(base, indent=1), encoding="utf-8")
    return root


def _sup(root: Path, monkeypatch, tmp_path: Path, **overrides) -> StrataSupervisor:
    dpc = tmp_path / "dpc-home"
    dpc.mkdir(exist_ok=True)
    monkeypatch.setattr(base_mod, "DPC_HOME", dpc)
    config = {
        "strata_install_dir": str(root),
        "strata_base_config": "strata-base.json",
        "conversation_cache_mib": 10240,
    }
    config.update(overrides)
    return StrataSupervisor("flash next", config)


class TestBuildStartConfigModelName:
    def test_alias_model_overrides_base_model_name(self, tmp_path, monkeypatch):
        root = _install(tmp_path, model_name=BASE_MODEL_NAME)
        sup = _sup(root, monkeypatch, tmp_path, model=ALIAS_MODEL_NAME)

        cfg = sup.build_start_config(5000)

        assert cfg["model_name"] == ALIAS_MODEL_NAME

    def test_alias_model_is_trimmed(self, tmp_path, monkeypatch):
        root = _install(tmp_path, model_name=BASE_MODEL_NAME)
        sup = _sup(root, monkeypatch, tmp_path, model=f"  {ALIAS_MODEL_NAME}  ")

        cfg = sup.build_start_config(5000)

        assert cfg["model_name"] == ALIAS_MODEL_NAME

    @pytest.mark.parametrize("alias_model", [None, "", "   "])
    def test_absent_or_blank_alias_model_preserves_base_model_name(
        self, tmp_path, monkeypatch, alias_model
    ):
        root = _install(tmp_path, model_name=BASE_MODEL_NAME)
        overrides = {} if alias_model is None else {"model": alias_model}
        sup = _sup(root, monkeypatch, tmp_path, **overrides)

        cfg = sup.build_start_config(5000)

        assert cfg["model_name"] == BASE_MODEL_NAME


class TestReloadRestartOnModelChange:
    def test_model_is_in_strata_flag_keys_and_changes_flag_signature(self, tmp_path):
        assert "model" in strata_provider_mod._STRATA_FLAG_KEYS
        cfg = {
            "strata_install_dir": str(_install(tmp_path)),
            "strata_base_config": "strata-base.json",
            "conversation_cache_mib": 10240,
            "model": BASE_MODEL_NAME,
        }
        sig = StrataProvider._flag_signature
        assert sig(cfg) != sig({**cfg, "model": ALIAS_MODEL_NAME})


class TestStartSmokeMatchesStartConfigModelName:
    @pytest.mark.asyncio
    async def test_smoke_model_matches_build_start_config_model_name(
        self, tmp_path, monkeypatch
    ):
        root = _install(tmp_path, model_name=BASE_MODEL_NAME)
        sup = _sup(root, monkeypatch, tmp_path, model=ALIAS_MODEL_NAME)
        expected_model = sup.build_start_config(5000)["model_name"]
        assert expected_model == ALIAS_MODEL_NAME

        posted = []

        async def fake_health_ok():
            return True

        async def fake_get(path, *_args, **_kwargs):
            assert path == "/props"
            return {"default_generation_settings": {}}

        async def fake_post(path, body, *_args, **_kwargs):
            posted.append((path, body))
            return {
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": SMOKE_TOOL, "arguments": '{"status": "ok"}'},
                        }],
                    },
                }]
            }

        monkeypatch.setattr(sup, "_health_ok", fake_health_ok)
        monkeypatch.setattr(sup, "_get", fake_get)
        monkeypatch.setattr(sup, "_post", fake_post)

        err = await sup._smoke()

        assert err is None
        assert len(posted) == 1
        path, body = posted[0]
        assert path == "/v1/chat/completions"
        assert body["model"] == expected_model
