"""`run_shell` refuses starting the configured ComfyUI's main.py (ADR-057 D6, slice S1).

From S1 DPC starts the install under `[comfyui] install_dir` itself on the first ComfyUI tool
call; a ComfyUI an agent's command starts is that command's child and dies at the next backend
restart. Every refusal below stands beside a command in the same folder that does not start it
and must still pass this check.

The platform is injected (`_on_windows`), so the Windows and the POSIX spellings run on the
Windows box and on the Linux CI runner alike. Those spellings name folders that exist on no host,
so whether DPC itself would start that install (`_dpc_starts_this_comfyui`, the supervisor's
`read_server_config`) is taken as yes for them; the tests that ask for `real_judgement` read real files:
only an install DPC would start is refused (both keys set and there, a loopback address).

Falsifier: make `_comfyui_main_py_refusal` return "" and every `refused` row, the
`_validate_command` row and the `run_shell` row go red; the `allowed` and unset rows must not move.
"""

import os
import sys
import types
from pathlib import Path

import pytest

from dpc_client_core.dpc_agent.tools import shell
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.dpc_agent.tools.shell import (
    _comfyui_main_py_refusal,
    _validate_command,
    run_shell,
)

WIN_DIR = r"C:\AI\ComfyUI"
WIN_PY = r"C:\AI\ComfyUI\venv\Scripts\python.exe"
POSIX_DIR = "/opt/ComfyUI"
POSIX_PY = "/opt/ComfyUI/venv/bin/python"


class _Settings:
    """`Settings.get(section, key, fallback)`: an absent key answers the fallback."""

    def __init__(self, values):
        self._values = values

    def get(self, section, key, fallback=None):
        if (section, key) in self._values:
            return self._values[(section, key)]
        if fallback is not None:
            return fallback
        raise KeyError(f"Setting not found: [{section}] {key}")


def _ctx(install_dir, python="", agent_root="", settings=True):
    values = {("comfyui", "install_dir"): install_dir, ("comfyui", "python"): python}
    service = types.SimpleNamespace(settings=_Settings(values)) if settings else None
    return types.SimpleNamespace(dpc_service=service, agent_root=agent_root)


@pytest.fixture
def real_judgement():
    """Asked for by a test that reads real files: the supervisor's own judgement stands."""


@pytest.fixture(autouse=True)
def _virtual_install(request, monkeypatch):
    if "real_judgement" not in request.fixturenames:
        monkeypatch.setattr(shell, "_dpc_starts_this_comfyui", lambda read: True)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(shell, "_on_windows", lambda: True)
    return _ctx(WIN_DIR, WIN_PY, agent_root=r"C:\Users\user\.dpc\agents\forge")


@pytest.fixture
def posix(monkeypatch):
    monkeypatch.setattr(shell, "_on_windows", lambda: False)
    return _ctx(POSIX_DIR, POSIX_PY, agent_root="/home/user/.dpc/agents/forge")


# (refused, allowed, cwd): the same folder, one starts main.py and one does not.
WINDOWS_PAIRS = [
    (rf"{WIN_PY} {WIN_DIR}\main.py --windows-standalone-build",
     rf'{WIN_PY} -c "import torch; print(torch.cuda.is_available())"', ""),
    (rf"cd /d {WIN_DIR} && python main.py", rf"cd /d {WIN_DIR} && dir", ""),
    (rf"cd {WIN_DIR} & python -s main.py --port 8189", rf"cd {WIN_DIR} & git pull", ""),
    ("py -3.11 c:/ai/comfyui/MAIN.PY", "py -3.11 -m pip list", ""),
    (rf'cmd /c "cd {WIN_DIR} && python main.py"', rf'cmd /c "cd {WIN_DIR} && pip list"', ""),
    (rf'start "ComfyUI" /D {WIN_DIR} python main.py',
     rf'start "" notepad {WIN_DIR}\main.py', ""),
    (rf'start /b {WIN_DIR}\venv\Scripts\python.exe {WIN_DIR}\main.py',
     rf'start /b {WIN_DIR}\venv\Scripts\python.exe -m pip list', ""),
    (rf"""powershell -Command "Start-Process -FilePath python -ArgumentList 'main.py --listen' -WorkingDirectory '{WIN_DIR}'" """,
     rf"""powershell -Command "Get-Content '{WIN_DIR}\main.py'" """, ""),
    (rf"""powershell -Command "Start-Process '{WIN_PY}' '{WIN_DIR}\main.py' -NoNewWindow" """,
     rf"""powershell -Command "Start-Process notepad '{WIN_DIR}\main.py'" """, ""),
    (rf'& "{WIN_PY}" "{WIN_DIR}\main.py"', rf'type "{WIN_DIR}\main.py"', ""),
    (rf"Set-Location {WIN_DIR}; python main.py", rf"Set-Location {WIN_DIR}; pip list", ""),
    ("python main.py", 'python -c "import torch"', WIN_DIR),
    (r"python .\main.py", r"findstr /n python .\main.py", WIN_DIR + "\\"),
    ("python -m main", "python -m pip list", WIN_DIR.lower()),
    ("uv run python main.py", "uv run pip list", WIN_DIR),
    ("uv run --python 3.11 main.py", "uv run --python 3.11 pip list", WIN_DIR),
    (r"main.py --listen", r"more main.py", WIN_DIR),
    (r'start "" main.py', r'start "" notepad main.py', WIN_DIR),
    (r"python ..\main.py", r"python ..\custom_nodes\x\main.py", WIN_DIR + r"\models"),
    # A PowerShell assignment in front of Start-Process: Forge's form in AI Studio, 2026-12-14
    # (A-POWERSHELL-ASSIGNMENT-OF-START-PROCESS-STARTS-COMFYUI-PAST-THE-RUN-SHELL-REFUSAL).
    (rf"""cd /d {WIN_DIR} && powershell -NoProfile -Command "$p=Start-Process -FilePath '{WIN_PY}' -ArgumentList 'main.py','--port','8189' -WorkingDirectory '{WIN_DIR}' -PassThru; Write-Output $p.Id" """,
     rf"""cd /d {WIN_DIR} && powershell -NoProfile -Command "$p=Get-Content '{WIN_DIR}\main.py'; Write-Output $p" """, ""),
    (rf"""powershell -Command "$p = Start-Process '{WIN_PY}' '{WIN_DIR}\main.py' -PassThru" """,
     rf"""powershell -Command "$p = Start-Process notepad '{WIN_DIR}\main.py' -PassThru" """, ""),
    (rf"""powershell -Command "$null =Start-Process -FilePath python -ArgumentList 'main.py' -WorkingDirectory '{WIN_DIR}'" """,
     rf"""powershell -Command "$null =Start-Process -FilePath python -ArgumentList 'other.py' -WorkingDirectory '{WIN_DIR}'" """, ""),
    (rf"""powershell -Command "$script:proc= Start-Process python main.py" """,
     rf"""powershell -Command "$script:proc= python -m pip list" """, WIN_DIR),
]

POSIX_PAIRS = [
    (f"{POSIX_PY} {POSIX_DIR}/main.py --listen 0.0.0.0",
     f'{POSIX_PY} -c "import torch"', ""),
    (f"cd {POSIX_DIR} && python3 main.py", f"cd {POSIX_DIR} && ls -la", ""),
    (f"cd {POSIX_DIR}/ && python3.12 ./main.py", f"cd {POSIX_DIR}/ && git pull", ""),
    (f"nohup python3 {POSIX_DIR}/main.py > comfy.log 2>&1 &", f"cat {POSIX_DIR}/main.py", ""),
    (f'bash -c "cd {POSIX_DIR} && ./main.py"', f'bash -c "cd {POSIX_DIR} && pip list"', ""),
    ("source venv/bin/activate && python main.py",
     "source venv/bin/activate && pip list", POSIX_DIR),
    (f"CUDA_VISIBLE_DEVICES=0 python {POSIX_DIR}//main.py",
     f"grep -n python {POSIX_DIR}/main.py", ""),
    ("setsid python -u main.py", "python -m py_compile main.py", POSIX_DIR),
    ("conda run -n comfy python main.py", "conda run -n comfy pip list", POSIX_DIR),
    (f"sudo -E env PATH=$PATH python3 {POSIX_DIR}/main.py", f"sudo -E env PATH=$PATH ls {POSIX_DIR}", ""),
]


@pytest.mark.parametrize("refused,allowed,cwd", WINDOWS_PAIRS)
def test_a_windows_spelling_that_starts_main_py_is_refused_and_its_neighbour_is_not(
    windows, refused, allowed, cwd
):
    assert _comfyui_main_py_refusal(refused, windows, cwd), refused
    assert not _comfyui_main_py_refusal(allowed, windows, cwd), allowed


@pytest.mark.parametrize("refused,allowed,cwd", POSIX_PAIRS)
def test_a_posix_spelling_that_starts_main_py_is_refused_and_its_neighbour_is_not(
    posix, refused, allowed, cwd
):
    assert _comfyui_main_py_refusal(refused, posix, cwd), refused
    assert not _comfyui_main_py_refusal(allowed, posix, cwd), allowed


def test_a_main_py_in_another_folder_is_not_comfyuis(posix):
    assert not _comfyui_main_py_refusal("python /opt/other/main.py", posix)
    assert not _comfyui_main_py_refusal("python /opt/ComfyUI/custom_nodes/x/main.py", posix)


@pytest.mark.parametrize("install_dir", [WIN_DIR + "\\", "c:/ai/comfyui/", "C:/AI/ComfyUI"])
def test_the_install_dir_is_read_case_blind_with_either_separator_and_a_trailing_slash(
    monkeypatch, install_dir
):
    monkeypatch.setattr(shell, "_on_windows", lambda: True)
    ctx = _ctx(install_dir)
    assert _comfyui_main_py_refusal(rf"python {WIN_DIR}\main.py", ctx)
    assert _comfyui_main_py_refusal(r"python C:/AI/COMFYUI/main.py", ctx)
    assert not _comfyui_main_py_refusal(rf"python {WIN_DIR}\main.py.bak", ctx)


def test_the_configured_python_counts_whatever_its_name(monkeypatch):
    monkeypatch.setattr(shell, "_on_windows", lambda: False)
    ctx = _ctx(POSIX_DIR, "/opt/envs/comfy/bin/comfy-python")
    assert _comfyui_main_py_refusal(f"/opt/envs/comfy/bin/comfy-python {POSIX_DIR}/main.py", ctx)
    assert not _comfyui_main_py_refusal(f"/opt/envs/comfy/bin/comfy-python -c 1", ctx)


def test_a_home_relative_install_dir_matches_a_home_relative_command(monkeypatch):
    monkeypatch.setattr(shell, "_on_windows", lambda: False)
    monkeypatch.setenv("HOME", "/home/user")
    monkeypatch.setenv("USERPROFILE", "/home/user")
    ctx = _ctx("~/ComfyUI")
    assert _comfyui_main_py_refusal("python ~/ComfyUI/main.py", ctx)
    assert _comfyui_main_py_refusal("python $HOME/ComfyUI/main.py", ctx)
    assert not _comfyui_main_py_refusal("ls ~/ComfyUI", ctx)


@pytest.mark.parametrize("ctx", [
    _ctx(""),
    _ctx("   "),
    _ctx(None),
    _ctx(WIN_DIR, settings=False),
    types.SimpleNamespace(agent_root=""),
    None,
], ids=["empty", "blank", "not-a-string", "no-settings", "no-service", "no-ctx"])
def test_with_no_install_configured_nothing_is_refused(monkeypatch, ctx):
    monkeypatch.setattr(shell, "_on_windows", lambda: True)
    for command in (rf"python {WIN_DIR}\main.py", rf"cd /d {WIN_DIR} && python main.py"):
        assert not _comfyui_main_py_refusal(command, ctx)


def test_an_absent_key_reads_as_unset(monkeypatch):
    monkeypatch.setattr(shell, "_on_windows", lambda: True)
    ctx = types.SimpleNamespace(
        dpc_service=types.SimpleNamespace(settings=_Settings({})), agent_root="")
    assert not _comfyui_main_py_refusal(rf"python {WIN_DIR}\main.py", ctx)


def test_the_gate_answers_tier_2_with_the_pointer_to_the_comfyui_tools(posix):
    verdict = _validate_command(f"cd {POSIX_DIR} && python main.py", posix)
    assert verdict is not None and verdict[0] == "tier2", verdict
    assert "main.py" in verdict[1] and "install_dir" in verdict[1]
    assert "DPC starts ComfyUI itself" in verdict[1] and "comfyui_*" in verdict[1]


# --- the real tool, on this host's own platform ----------------------------------------------

def _real_ctx(root: Path, install: Path, **more: str) -> ToolContext:
    ctx = ToolContext(agent_root=root, internal_call=True)
    ctx.firewall = None
    values = {("comfyui", "install_dir"): str(install), ("comfyui", "python"): sys.executable}
    values.update({("comfyui", key): value for key, value in more.items()})
    ctx.dpc_service = types.SimpleNamespace(settings=_Settings(values))
    return ctx


def test_only_an_install_dpc_would_start_is_refused(tmp_path, real_judgement):
    install = tmp_path / "ComfyUI"
    install.mkdir()
    (install / "main.py").write_text("", encoding="utf-8")
    command = f'"{sys.executable}" "{install / "main.py"}"'
    assert _comfyui_main_py_refusal(command, _real_ctx(tmp_path, install)), "both keys set, loopback"
    assert _comfyui_main_py_refusal(command, _real_ctx(tmp_path, install, api_url="http://localhost:8190"))
    for half in ({"python": ""}, {"python": str(tmp_path / "gone" / "python.exe")},
                 {"api_url": "http://203.0.113.5:8188"}, {"api_url": "https://127.0.0.1:8188"}):
        assert not _comfyui_main_py_refusal(command, _real_ctx(tmp_path, install, **half)), half
    (install / "main.py").unlink()
    assert not _comfyui_main_py_refusal(command, _real_ctx(tmp_path, install)), "no main.py: nothing to start"


def test_run_shell_does_not_start_main_py_and_runs_its_neighbour(tmp_path, real_judgement):
    install = tmp_path / "ComfyUI"
    install.mkdir()
    marker = tmp_path / "started.txt"
    (install / "main.py").write_text(
        f"open({str(marker)!r}, 'w').write('started')\n", encoding="utf-8")
    ctx = _real_ctx(tmp_path, install)
    python = f'"{sys.executable}"'

    text = run_shell(ctx, f'{python} "{install / "main.py"}"')

    assert text.startswith("⛔ Command blocked by safety guardrails"), text
    assert "comfyui_*" in text and "Not run" in text
    assert not marker.exists(), "main.py ran"

    # Another script in the same folder, by the bare name: an interpreter outside the sandbox
    # and `python -c` each ask for approval on their own.
    (install / "check.py").write_text("print(6 * 7)\n", encoding="utf-8")
    text = run_shell(ctx, "python check.py", cwd=str(install))
    assert "42" in text, text
    assert not marker.exists()


def test_run_shell_refuses_the_relative_spelling_after_cd(tmp_path, real_judgement):
    install = tmp_path / "ComfyUI"
    install.mkdir()
    marker = tmp_path / "started.txt"
    (install / "main.py").write_text(
        f"open({str(marker)!r}, 'w').write('started')\n", encoding="utf-8")
    ctx = _real_ctx(tmp_path, install)
    cd = f'cd /d "{install}"' if os.name == "nt" else f'cd "{install}"'

    text = run_shell(ctx, f'{cd} && "{sys.executable}" main.py')

    assert text.startswith("⛔ Command blocked by safety guardrails"), text
    assert not marker.exists()


SPACED_DIR = r"C:\Program Files\ComfyUI"


@pytest.mark.parametrize("command, refused", [
    (rf"""Start-Process python -ArgumentList '"{SPACED_DIR}\main.py"'""", True),
    (rf"""Start-Process python -ArgumentList '"{SPACED_DIR}\main.py" --listen'""", True),
    (rf"""Start-Process -FilePath python -ArgumentList @('"{SPACED_DIR}\main.py"', '--cpu')""", True),
    (rf"""Start-Process python -ArgumentList '"{SPACED_DIR}\other.py"'""", False),
    (rf"""Start-Process python -ArgumentList '"{SPACED_DIR}\main.py.bak"'""", False),
    (rf"""Start-Process notepad -ArgumentList '"{SPACED_DIR}\main.py"'""", False),
])
def test_a_quoted_install_path_with_a_space_in_start_process_is_read_whole(monkeypatch, command, refused):
    """S1 review: `-ArgumentList` was split at every blank, so a quoted path with a space slipped by."""
    monkeypatch.setattr(shell, "_on_windows", lambda: True)
    ctx = _ctx(SPACED_DIR, SPACED_DIR + r"\venv\Scripts\python.exe")
    assert bool(_comfyui_main_py_refusal(command, ctx)) is refused
