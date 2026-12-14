"""Pre-import native thread limits and non-importing torch GPU probe in run_service."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

_THREAD_ENV_KEYS = (
    "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "OMP_NUM_THREADS",
    "TOKENIZERS_PARALLELISM",
)
_SAVED_ENV_KEYS = ("HF_HUB_OFFLINE", *_THREAD_ENV_KEYS)
_saved_env = {k: os.environ.get(k) for k in _SAVED_ENV_KEYS}

import run_service  # noqa: E402

for _k, _v in _saved_env.items():
    if _v is None:
        os.environ.pop(_k, None)
    else:
        os.environ[_k] = _v


def _fake_spec(origin: Path):
    return SimpleNamespace(origin=str(origin))


def test_configure_native_thread_limits_sets_expected_defaults():
    env: dict[str, str] = {}
    configured = run_service.configure_native_thread_limits(env)

    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["NUMEXPR_NUM_THREADS"] == "1"
    assert env["TOKENIZERS_PARALLELISM"] == "false"
    assert 1 <= int(env["OMP_NUM_THREADS"]) <= 16
    assert configured == env


def test_configure_native_thread_limits_preserves_existing_user_values():
    env = {
        "OPENBLAS_NUM_THREADS": "4",
        "NUMEXPR_NUM_THREADS": "3",
        "OMP_NUM_THREADS": "2",
        "TOKENIZERS_PARALLELISM": "true",
    }
    configured = run_service.configure_native_thread_limits(env)

    assert configured == {
        "OPENBLAS_NUM_THREADS": "4",
        "NUMEXPR_NUM_THREADS": "3",
        "OMP_NUM_THREADS": "2",
        "TOKENIZERS_PARALLELISM": "true",
    }
    assert env == configured


def test_subprocess_import_sets_limits_before_numpy_and_never_imports_torch():
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    for key in _THREAD_ENV_KEYS:
        env.pop(key, None)

    probe = (
        "import builtins, json, os, sys\n"
        "keys = ('OPENBLAS_NUM_THREADS', 'NUMEXPR_NUM_THREADS', "
        "'OMP_NUM_THREADS', 'TOKENIZERS_PARALLELISM')\n"
        "_real_import = builtins.__import__\n"
        "env_at_numpy_import = None\n"
        "def _spy_import(name, globals=None, locals=None, fromlist=(), level=0):\n"
        "    global env_at_numpy_import\n"
        "    if env_at_numpy_import is None and (name == 'numpy' or name.startswith('numpy.')):\n"
        "        env_at_numpy_import = {k: os.environ.get(k) for k in keys}\n"
        "    return _real_import(name, globals, locals, fromlist, level)\n"
        "builtins.__import__ = _spy_import\n"
        "import run_service\n"
        "run_service.dependency_setup()\n"
        "print(json.dumps({\n"
        "    'env_after': {k: os.environ.get(k) for k in keys},\n"
        "    'env_at_numpy': env_at_numpy_import,\n"
        "    'torch_imported': 'torch' in sys.modules,\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(run_service.__file__).parent),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])

    assert payload["torch_imported"] is False
    for snapshot in (payload["env_after"], payload["env_at_numpy"]):
        assert snapshot is not None
        assert snapshot["OPENBLAS_NUM_THREADS"] == "1"
        assert snapshot["NUMEXPR_NUM_THREADS"] == "1"
        assert snapshot["TOKENIZERS_PARALLELISM"] == "false"
        assert 1 <= int(snapshot["OMP_NUM_THREADS"]) <= 16


def test_subprocess_import_respects_user_thread_overrides():
    env = os.environ.copy()
    env["CUDA_VISIBLE_DEVICES"] = "-1"
    env["OPENBLAS_NUM_THREADS"] = "4"
    env["OMP_NUM_THREADS"] = "2"
    env["TOKENIZERS_PARALLELISM"] = "true"
    env.pop("NUMEXPR_NUM_THREADS", None)

    probe = (
        "import json, os\n"
        "import run_service\n"
        "print(json.dumps({\n"
        "    'OPENBLAS_NUM_THREADS': os.environ.get('OPENBLAS_NUM_THREADS'),\n"
        "    'NUMEXPR_NUM_THREADS': os.environ.get('NUMEXPR_NUM_THREADS'),\n"
        "    'OMP_NUM_THREADS': os.environ.get('OMP_NUM_THREADS'),\n"
        "    'TOKENIZERS_PARALLELISM': os.environ.get('TOKENIZERS_PARALLELISM'),\n"
        "}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(Path(run_service.__file__).parent),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout.strip().splitlines()[-1])

    assert observed == {
        "OPENBLAS_NUM_THREADS": "4",
        "NUMEXPR_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "2",
        "TOKENIZERS_PARALLELISM": "true",
    }


def test_dependency_setup_skips_probe_and_import_for_cuda_torch_build(
    tmp_path, monkeypatch
):
    pkg = tmp_path / "torch"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "version.py").write_text(
        "from typing import Optional\n"
        "cuda: Optional[str] = '12.8'\n"
        "hip: Optional[str] = None\n"
        "rocm: Optional[str] = None\n",
        encoding="utf-8",
    )

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: _fake_spec(pkg / "__init__.py") if name == "torch" else None,
    )

    import dpc_client_core.dpc_agent.tools.process as process_tools

    probe_calls = []
    monkeypatch.setattr(
        process_tools,
        "run_probe",
        lambda *a, **k: probe_calls.append((a, k)),
    )

    run_service.dependency_setup()

    assert probe_calls == []
    assert "torch" not in sys.modules


def test_dependency_setup_warns_when_cpu_only_torch_and_nvidia_gpu_present(
    tmp_path, monkeypatch, capsys
):
    pkg = tmp_path / "torch"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "version.py").write_text(
        "cuda = None\n"
        "hip = None\n"
        "rocm = None\n",
        encoding="utf-8",
    )

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: _fake_spec(pkg / "__init__.py") if name == "torch" else None,
    )

    import dpc_client_core.dpc_agent.tools.process as process_tools

    probe_calls = []

    def fake_run_probe(cmd, **kwargs):
        probe_calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout="NVIDIA GeForce RTX 4090\n")

    monkeypatch.setattr(process_tools, "run_probe", fake_run_probe)

    run_service.dependency_setup()

    out = capsys.readouterr().out
    assert len(probe_calls) == 1
    assert probe_calls[0][0][0] == "nvidia-smi"
    assert "[DPC] NVIDIA GPU detected (NVIDIA GeForce RTX 4090) but torch lacks CUDA." in out
    assert "torch" not in sys.modules


def test_dependency_setup_returns_silently_when_torch_is_not_installed(
    monkeypatch, capsys
):
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None)

    import dpc_client_core.dpc_agent.tools.process as process_tools

    probe_calls = []
    monkeypatch.setattr(
        process_tools,
        "run_probe",
        lambda *a, **k: probe_calls.append((a, k)),
    )

    run_service.dependency_setup()

    assert probe_calls == []
    assert capsys.readouterr().out == ""


def test_torch_build_has_gpu_backend_handles_rocm_hip_and_corrupt_version(
    tmp_path, monkeypatch
):
    pkg = tmp_path / "torch"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    monkeypatch.delitem(sys.modules, "torch", raising=False)
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a, **k: _fake_spec(pkg / "__init__.py") if name == "torch" else None,
    )

    (pkg / "version.py").write_text("rocm = '6.2'\n", encoding="utf-8")
    assert run_service._torch_build_has_gpu_backend() is True

    (pkg / "version.py").write_text("not valid python (", encoding="utf-8")
    assert run_service._torch_build_has_gpu_backend() is None

    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False)),
    )
    assert run_service._torch_build_has_gpu_backend() is False
