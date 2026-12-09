"""ADR-049 (Zcode #120): only the owner sets a chat's audience mark and the firewall's rules.
An agent writes neither `~/.dpc/privacy_rules.json` nor a chat's `settings.json`, on any turn
and through any write tool or a command naming the file; read_file still reads them where it
may, and a node's own entries for an agent are checked on save as a node group's are.
"""
from __future__ import annotations

import pytest

from dpc_client_core.dpc_agent.tools.core import owner_setting_reason
from dpc_client_core.dpc_agent.tools.shell import _closed_shell_path
from dpc_client_core.firewall import ContextFirewall
from tests.test_a_turn_that_is_not_the_owners_opens_no_private_file import (  # noqa: F401
    mixed, owner, world,
)


@pytest.fixture
def dpc(world, monkeypatch):
    home = world.tmp / "home" / ".dpc"
    (home / "conversations" / "group-0a52389f2bb6-friends").mkdir(parents=True)
    (home / "conversations" / "group-0a52389f2bb6-friends" / "settings.json").write_text("{}", encoding="utf-8")
    (home / "privacy_rules.json").write_text("{}", encoding="utf-8")
    return home


def test_the_two_files_are_named_and_their_neighbours_are_not(dpc):
    assert owner_setting_reason(dpc / "privacy_rules.json")
    assert owner_setting_reason(dpc / "conversations" / "group-0a52389f2bb6-friends" / "settings.json")
    assert owner_setting_reason(dpc / "conversations" / "group-0a52389f2bb6-friends" / "history.json") is None
    assert owner_setting_reason(dpc / "conversations" / "settings.json") is None
    assert owner_setting_reason(dpc / "providers.json") is None


def test_the_write_gate_refuses_them_even_on_the_owners_turn_and_reads_pass(dpc, world):
    """The gate every write tool goes through (_resolve_file_path -> gate_path): whatever
    grant let the path through before it, a write or delete of either file stops here."""
    from dpc_client_core.dpc_agent.tools.core import gate_path
    settings = dpc / "conversations" / "group-0a52389f2bb6-friends" / "settings.json"
    for target in (settings, dpc / "privacy_rules.json"):
        for how in ("wrote", "deleted"):
            with pytest.raises(PermissionError, match="only the owner changes"):
                gate_path(owner(world), target, how)
        assert gate_path(owner(world), target, "opened") == target


@pytest.mark.parametrize("command", [
    "echo {{}} > {settings}", "type {rules}", "copy x.json {rules}",
])
def test_a_command_naming_either_file_is_refused_on_any_turn(dpc, world, command):
    settings = dpc / "conversations" / "group-0a52389f2bb6-friends" / "settings.json"
    cmd = command.format(settings=settings, rules=dpc / "privacy_rules.json")
    for ctx in (owner(world), mixed(world)):
        reason = _closed_shell_path(ctx, cmd)
        assert "only the owner changes" in reason and "read_file" in reason, (cmd, reason)


def test_a_command_naming_a_neighbour_is_not_refused_for_it(dpc, world):
    assert _closed_shell_path(owner(world), f"type {dpc / 'providers.json'}") == ""


@pytest.mark.parametrize("entry", ["memory_layers:L66", "skills:everything"])
def test_a_nodes_malformed_agent_entry_is_refused_on_save(entry):
    ok, errors = ContextFirewall.validate_config(
        {"nodes": {"dpc-node-" + "c" * 32: {entry: "deny"}}})
    assert not ok and any(entry in e for e in errors)


def test_a_nodes_well_formed_agent_entry_is_accepted():
    ok, errors = ContextFirewall.validate_config(
        {"nodes": {"dpc-node-" + "c" * 32: {"memory_layers:L6": "deny", "skills:shareable": "deny"}}})
    assert ok, errors
