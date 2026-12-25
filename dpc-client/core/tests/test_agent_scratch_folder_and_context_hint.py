"""Tests for AN-AGENT-WORKING-IN-THE-DPC-TEMP-FOLDER-PAYS-AN-APPROVAL-PER-COMMAND-AND-CANNOT-POST-WHAT-IT-MADE (option 1).

Covers:
1. ensure_agent_dirs creates `<agent_root>/scratch` (fresh and existing agent dirs, idempotent),
   and _AGENT_GITIGNORE / init_agent_git_repo ignore `scratch/`.
2. _build_runtime_section exposes `scratch_dir` on owner turns and omits it on non-owner turns.
3. _build_capabilities_section names `<agent_root>/scratch` and states the rule for
   `run_shell` and `chat_post_file` inside vs outside sandbox (including `~/.dpc/temp` and
   `chats/<chat_id>/`).
4. `shell._validate_command` passes commands inside `<agent_root>/scratch` at Tier 0 (None),
   while `<dpc_home>/temp/...` outside sandbox still triggers Tier 1 (`outside sandbox`).
5. `chat_post_file` / `_dpc_home_refusal`:
   - valid PNG in `<agent_root>/scratch/mask_ab_sheet.png` succeeds;
   - `.py` script in `<agent_root>/scratch/measure.py` is still refused by content allow-list;
   - valid PNG in `<dpc_home>/temp/mask_ab_sheet.png` is still refused even when `~/.dpc/temp`
     is in `sandbox_extensions.read_write`, and names `<agent_root>/scratch` in the refusal;
   - another agent's `scratch/` is still refused;
   - `OTHER_NODE_TURN` points to `<agent_root>/chats/<conversation_id>`, `STRANGER_TURN` omits
     `scratch/`.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import agent as agent_mod
from dpc_client_core.dpc_agent.context import (
    _build_capabilities_section,
    _build_runtime_section,
)
from dpc_client_core.dpc_agent.tools import chat_files, shell
from dpc_client_core.dpc_agent.utils import (
    _AGENT_GITIGNORE,
    AGENT_SCRATCH_DIRNAME,
    auto_commit_agent_change,
    ensure_agent_dirs,
    init_agent_git_repo,
)
from dpc_client_core.firewall import ContextFirewall
from tests.test_chat_post_file_copies_a_file_into_the_agents_own_chat_and_the_answer_carries_it import (
    CID,
    _tool_results,
    _World,
    home,  # noqa: F401
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"SCRATCH-PNG-TEST" + b"\x00" * 64


class _StubFirewall:
    def get_tool_setting(self, *args, **kwargs):
        return []


class _ShellCtx:
    """Minimal ToolContext-compatible sandbox stub for `shell._validate_command`."""

    internal_call = True

    def __init__(self, sandbox: pathlib.Path):
        self.firewall = _StubFirewall()
        self.agent_root = str(sandbox)
        self._sandbox = sandbox.resolve()

    def validate_extended_path(self, path: str, require_write: bool = False):
        resolved = pathlib.Path(str(path)).expanduser().resolve()
        if self._sandbox not in resolved.parents and resolved != self._sandbox:
            raise PermissionError(f"{path} is outside {self._sandbox}")
        return resolved


def _firewall_with_temp_rw(tmp_path: pathlib.Path, home_dir: pathlib.Path) -> ContextFirewall:
    tools = {"chat_post_file": True}
    temp_dir = str(home_dir / ".dpc" / "temp")
    rules = {
        "dpc_agent": {"enabled": True, "tools": tools},
        "agent_profiles": {
            CID: {
                "tools": tools,
                "sandbox_extensions": {
                    "extended_read_enabled": True,
                    "read_only": [temp_dir],
                    "read_write": [temp_dir],
                },
            }
        },
    }
    rules_path = tmp_path / "privacy_rules_temp_rw.json"
    rules_path.write_text(json.dumps(rules), encoding="utf-8")
    return ContextFirewall(rules_path)


def test_ensure_agent_dirs_creates_scratch_and_gitignore_ignores_it(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / ".dpc"))
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))

    # Fresh agent dir
    ensure_agent_dirs(CID)
    root = tmp_path / ".dpc" / "agents" / CID
    scratch = root / AGENT_SCRATCH_DIRNAME
    assert scratch.is_dir()

    # Pre-existing agent dir that lacked scratch/ gets it on re-run (idempotent)
    scratch.rmdir()
    assert not scratch.exists()
    ensure_agent_dirs(CID)
    ensure_agent_dirs(CID)
    assert scratch.is_dir()

    # _AGENT_GITIGNORE & init_agent_git_repo ignore scratch/
    assert "scratch/" in _AGENT_GITIGNORE
    init_agent_git_repo(CID)
    gitignore_lines = (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "scratch/" in gitignore_lines


def test_runtime_section_includes_scratch_dir_on_owner_turn_and_omits_on_foreign(tmp_path):
    owner_text = _build_runtime_section(tmp_path, {"id": CID, "type": "chat"}, owner_turn=True)
    owner_data = json.loads(owner_text.split("\n\n", 1)[1])
    assert owner_data["scratch_dir"] == str(tmp_path / AGENT_SCRATCH_DIRNAME)

    foreign_text = _build_runtime_section(tmp_path, {"id": "group-a", "type": "chat"}, owner_turn=False)
    foreign_data = json.loads(foreign_text.split("\n\n", 1)[1])
    assert "scratch_dir" not in foreign_data


def test_capabilities_section_names_scratch_folder_and_sandbox_rule(tmp_path):
    text = _build_capabilities_section(
        tmp_path,
        {"read_file", "run_shell", "chat_post_file"},
        {"read_file": True, "run_shell": True, "chat_post_file": True},
    )
    expected_scratch = str(tmp_path / AGENT_SCRATCH_DIRNAME)
    assert f"Scratch folder: `{expected_scratch}`" in text
    assert "run_shell" in text
    assert "chat_post_file" in text
    assert "~/.dpc/temp" in text
    assert "chats/<chat_id>/" in text
    assert "Owner-only" not in text
    assert "Disabled by firewall" not in text


def test_shell_validate_allows_agent_scratch_and_still_flags_dpc_temp(tmp_path, monkeypatch):
    dpc_home = tmp_path / "home" / ".dpc"
    agent_root = dpc_home / "agents" / CID
    scratch = agent_root / AGENT_SCRATCH_DIRNAME
    scratch.mkdir(parents=True)
    shared_temp = dpc_home / "temp"
    shared_temp.mkdir(parents=True)

    monkeypatch.setattr(shell, "_names_at_drive_root", lambda drive: frozenset(), raising=False)
    ctx = _ShellCtx(agent_root)

    # Inside <agent_root>/scratch: Tier 0 (None)
    assert shell._validate_command(f"python {scratch / 'm1_qc.py'}", ctx) is None

    # Outside sandbox in shared ~/.dpc/temp: still Tier 1 approval required
    violation = shell._validate_command(f"python {shared_temp / 'm1_qc.py'}", ctx)
    assert violation is not None
    assert violation[0] == "tier1"
    assert "Command accesses path outside sandbox:" in violation[1]


@pytest.mark.asyncio
async def test_chat_post_file_allows_scratch_png_and_refuses_script_and_shared_temp(tmp_path, home, monkeypatch):
    w = _World(tmp_path, home, monkeypatch)
    fw_temp_rw = _firewall_with_temp_rw(tmp_path, home)
    w.agent._firewall = fw_temp_rw
    w.manager.firewall = fw_temp_rw

    agent_root = home / ".dpc" / "agents" / CID
    scratch = agent_root / AGENT_SCRATCH_DIRNAME
    scratch.mkdir(parents=True, exist_ok=True)
    sheet = scratch / "mask_ab_sheet.png"
    sheet.write_bytes(PNG_BYTES)
    script = scratch / "measure.py"
    script.write_text("print('hi')\n", encoding="utf-8")

    # Relative path inside own scratch/ succeeds
    await w.turn([{"path": f"{AGENT_SCRATCH_DIRNAME}/mask_ab_sheet.png"}])
    assert "Posted mask_ab_sheet.png" in _tool_results(w)

    # Disallowed content (.py) in own scratch/ is still refused by the allow-list
    await w.turn([{"path": f"{AGENT_SCRATCH_DIRNAME}/measure.py"}])
    assert "chat_post_file refused" in _tool_results(w)
    assert "Posted measure.py" not in _tool_results(w)

    # Shared ~/.dpc/temp stays refused even when present in sandbox_extensions.read_write,
    # and points the agent to `<agent_root>/scratch`.
    shared_temp = home / ".dpc" / "temp"
    shared_temp.mkdir(parents=True, exist_ok=True)
    shared_sheet = shared_temp / "mask_ab_sheet.png"
    shared_sheet.write_bytes(PNG_BYTES)

    def _flatten_text(val) -> str:
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            return "\n".join(_flatten_text(v) for v in val.values())
        if isinstance(val, list):
            return "\n".join(_flatten_text(v) for v in val)
        return str(val)

    await w.turn([{"path": str(shared_sheet)}])
    out_text = _flatten_text(json.loads(_tool_results(w)))
    assert "inside the DPC home, outside the agent's own directory" in out_text
    assert str(scratch) in out_text
    assert "~/.dpc/temp" in out_text
    assert "Posted" not in out_text


def test_dpc_home_refusal_respects_other_agent_and_turn_audience(tmp_path, monkeypatch):
    dpc_home = tmp_path / ".dpc"
    monkeypatch.setattr(chat_files, "_dpc_home", lambda: dpc_home)
    agent_root = dpc_home / "agents" / CID
    other_scratch = dpc_home / "agents" / "agent_other" / AGENT_SCRATCH_DIRNAME / "sheet.png"
    shared_temp_file = dpc_home / "temp" / "sheet.png"

    # Owner turn: another agent's scratch is still refused, hints own scratch
    owner_ctx = SimpleNamespace(
        agent_root=agent_root,
        turn_class=agent_mod.OWNER_TURN,
        open_layers=agent_mod.ALL_MEMORY_LAYERS,
        conversation_id=CID,
    )
    refusal_other = chat_files._dpc_home_refusal(owner_ctx, other_scratch)
    assert refusal_other is not None
    assert "inside the DPC home, outside the agent's own directory" in refusal_other
    assert str(agent_root / AGENT_SCRATCH_DIRNAME) in refusal_other

    # Foreign group turn: hints this chat's chats/<id> folder, NOT owner's scratch/
    group_ctx = SimpleNamespace(
        agent_root=agent_root,
        turn_class=agent_mod.OTHER_NODE_TURN,
        open_layers=frozenset(),
        conversation_id="group-abc",
    )
    refusal_group = chat_files._dpc_home_refusal(group_ctx, shared_temp_file)
    assert refusal_group is not None
    assert str(agent_root / "chats" / "group-abc") in refusal_group
    assert AGENT_SCRATCH_DIRNAME not in refusal_group

    # Stranger turn with no chat folder: does not suggest scratch/ or a chat folder
    stranger_ctx = SimpleNamespace(
        agent_root=agent_root,
        turn_class=agent_mod.STRANGER_TURN,
        open_layers=frozenset(),
        conversation_id="",
    )
    refusal_stranger = chat_files._dpc_home_refusal(stranger_ctx, shared_temp_file)
    assert refusal_stranger is not None
    assert "inside the DPC home, outside the agent's own directory" in refusal_stranger
    assert AGENT_SCRATCH_DIRNAME not in refusal_stranger
    assert "~/.dpc/temp" not in refusal_stranger


def test_existing_agent_gitignore_gets_scratch_appended_once_without_altering_other_lines(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DPC_HOME", str(tmp_path / ".dpc"))
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))

    ensure_agent_dirs(CID)
    init_agent_git_repo(CID)
    root = tmp_path / ".dpc" / "agents" / CID
    gitignore_path = root / ".gitignore"

    # Old-style .gitignore lacking scratch/ and lacking a trailing newline
    legacy = "task_results/\nlogs/\n# scratch/\ncustom_keep.bin"
    gitignore_path.write_text(legacy, encoding="utf-8")

    ensure_agent_dirs(CID)
    ensure_agent_dirs(CID)
    init_agent_git_repo(CID)
    init_agent_git_repo(CID)

    lines = gitignore_path.read_text(encoding="utf-8").splitlines()
    assert lines[:4] == ["task_results/", "logs/", "# scratch/", "custom_keep.bin"]
    assert lines.count("scratch/") == 1

    # auto_commit_agent_change (which runs git add -A when paths is None) must not commit scratch/
    (root / AGENT_SCRATCH_DIRNAME / "sheet.png").write_bytes(PNG_BYTES)
    (root / "notes.txt").write_text("tracked\n", encoding="utf-8")
    auto_commit_agent_change(root, "chore: test scratch ignored")

    tracked = subprocess.run(
        ["git", "ls-files"], cwd=str(root), capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert "notes.txt" in tracked
    assert f"{AGENT_SCRATCH_DIRNAME}/sheet.png" not in tracked

    # Neighboring: already ignoring /scratch/ or scratch keeps the file byte-identical
    for active in ("task_results/\n/scratch/\n", "task_results/\nscratch\n"):
        gitignore_path.write_text(active, encoding="utf-8")
        ensure_agent_dirs(CID)
        assert gitignore_path.read_text(encoding="utf-8") == active

    # Neighboring: existing repo with .git and no .gitignore gets one with scratch/
    gitignore_path.unlink()
    ensure_agent_dirs(CID)
    assert gitignore_path.read_text(encoding="utf-8").splitlines() == ["scratch/"]
