"""Access & Paths showed the global extended paths for every agent.

get_agent_permissions_summary took the tools per profile but the extended paths and
the capability flags from the global dpc_agent block. It now reads them as enforcement
does (get_extended_paths, the same check is_extended_path_allowed runs), so the summary
of an agent is what that agent gets.
"""

from __future__ import annotations

import json
import os

import pytest

from dpc_client_core.firewall import ContextFirewall


def _fw(tmp_path, rules):
    f = tmp_path / "privacy_rules.json"
    f.write_text(json.dumps(rules), encoding="utf-8")
    return ContextFirewall(f)


def _n(p):
    return str(p.resolve())


@pytest.fixture
def dirs(tmp_path):
    d = {k: tmp_path / k for k in ("g_ro", "g_rw", "a_ro", "a_rw", "b_ro", "b_rw")}
    for p in d.values():
        p.mkdir()
    return d


@pytest.fixture
def fw(tmp_path, dirs):
    rules = {
        "dpc_agent": {
            "enabled": True,
            "personal_context_access": False,
            "sandbox_extensions": {
                "read_only": [str(dirs["g_ro"])], "read_write": [str(dirs["g_rw"])],
            },
        },
        "agent_profiles": {
            "agent_a": {
                "enabled": True,
                "personal_context_access": True,
                "sandbox_extensions": {
                    "read_only": [str(dirs["a_ro"])], "read_write": [str(dirs["a_rw"])],
                    "extended_write_enabled": True,
                },
            },
            "agent_b": {
                "enabled": True,
                "sandbox_extensions": {
                    "read_only": [str(dirs["b_ro"])], "read_write": [],
                    "extended_read_enabled": False,
                },
            },
            "agent_plain": {"enabled": True},
        },
    }
    return _fw(tmp_path, rules)


def test_each_agent_summary_shows_its_own_paths_and_root(fw, dirs):
    a = fw.get_agent_permissions_summary("agent_a")["sandbox_paths"]
    b = fw.get_agent_permissions_summary("agent_b")["sandbox_paths"]
    assert a["read_only"] == [_n(dirs["a_ro"])]
    assert a["read_write"] == [_n(dirs["a_rw"])]
    assert b["read_only"] == [_n(dirs["b_ro"])]
    assert b["read_write"] == []
    assert a["agent_root"].endswith(os.path.join("agents", "agent_a"))
    assert b["agent_root"].endswith(os.path.join("agents", "agent_b"))


def test_a_profile_without_sandbox_extensions_shows_the_global_block(fw, dirs):
    # is_extended_path_allowed reads the global block for such a profile.
    s = fw.get_agent_permissions_summary("agent_plain")["sandbox_paths"]
    assert s["read_only"] == [_n(dirs["g_ro"])]
    assert s["read_write"] == [_n(dirs["g_rw"])]
    assert fw.is_extended_path_allowed(str(dirs["g_ro"] / "x"), profile_name="agent_plain")


def test_the_summary_lists_what_the_sandbox_check_allows(fw, dirs):
    for aid in ("agent_a", "agent_b", "agent_plain"):
        s = fw.get_agent_permissions_summary(aid)["sandbox_paths"]
        for p in s["read_only"]:
            assert fw.is_extended_path_allowed(os.path.join(p, "f"), profile_name=aid)
        for p in s["read_write"]:
            assert fw.is_extended_path_allowed(os.path.join(p, "f"), require_write=True, profile_name=aid)
    # and a global path is not granted to an agent with its own block
    assert not fw.is_extended_path_allowed(str(dirs["g_ro"] / "x"), profile_name="agent_a")
    assert _n(dirs["g_ro"]) not in fw.get_agent_permissions_summary("agent_a")["sandbox_paths"]["read_only"]


def test_extended_read_and_write_gates_are_per_profile(fw):
    a = fw.get_agent_permissions_summary("agent_a")["sandbox_paths"]
    b = fw.get_agent_permissions_summary("agent_b")["sandbox_paths"]
    plain = fw.get_agent_permissions_summary("agent_plain")["sandbox_paths"]
    assert (a["extended_read_enabled"], a["extended_write_enabled"]) == (True, True)
    assert (b["extended_read_enabled"], b["extended_write_enabled"]) == (False, False)
    # no value anywhere: read defaults on, write defaults off
    assert (plain["extended_read_enabled"], plain["extended_write_enabled"]) == (True, False)


@pytest.mark.parametrize("ident", ["", None, "default"])
def test_an_empty_or_default_id_is_the_node_default_not_agent_001(fw, dirs, ident):
    s = fw.get_agent_permissions_summary(ident)
    assert s["scope"] == "node_default"
    assert s["agent_id"] == "default"
    assert s["sandbox_paths"]["agent_root"] is None
    assert s["sandbox_paths"]["read_only"] == [_n(dirs["g_ro"])]
    assert s["sandbox_paths"]["read_write"] == [_n(dirs["g_rw"])]


def test_a_named_agent_summary_is_scoped_agent(fw):
    assert fw.get_agent_permissions_summary("agent_a")["scope"] == "agent"


def test_capabilities_are_read_per_profile(fw):
    assert fw.get_agent_permissions_summary("agent_a")["capabilities"]["personal_context_access"] is True
    assert fw.get_agent_permissions_summary("agent_b")["capabilities"]["personal_context_access"] is False
    assert fw.get_agent_permissions_summary("")["capabilities"]["personal_context_access"] is False


def test_a_disabled_profile_has_no_archive_access_and_is_not_enabled(tmp_path):
    fw = _fw(tmp_path, {
        "dpc_agent": {"enabled": True},
        "agent_profiles": {"agent_off": {"enabled": False}, "agent_on": {"enabled": True}},
    })
    off = fw.get_agent_permissions_summary("agent_off")
    on = fw.get_agent_permissions_summary("agent_on")
    assert off["enabled"] is False and off["archive_access"] is False
    assert on["enabled"] is True and on["archive_access"] is True


def test_global_agent_disabled_closes_the_node_default(tmp_path):
    fw = _fw(tmp_path, {"dpc_agent": {"enabled": False, "personal_context_access": True}})
    s = fw.get_agent_permissions_summary("")
    assert s["enabled"] is False
    assert s["capabilities"]["personal_context_access"] is False


@pytest.mark.parametrize("agent_flag", [True, False])
def test_the_node_switch_off_closes_every_agent_whatever_its_own_flag(tmp_path, dirs, agent_flag):
    fw = _fw(tmp_path, {
        "dpc_agent": {"enabled": False, "sandbox_extensions": {"read_only": [str(dirs["g_ro"])]}},
        "agent_profiles": {"agent_a": {
            "enabled": agent_flag, "personal_context_access": True,
            "sandbox_extensions": {"read_only": [str(dirs["a_ro"])], "read_write": [str(dirs["a_rw"])]},
        }},
    })
    s = fw.get_agent_permissions_summary("agent_a")
    assert s["enabled"] is False and s["reason"] == "dpc_agent_disabled"
    assert s["tools"]["core_enabled"] == [] and s["archive_access"] is False
    assert s["sandbox_paths"]["read_only"] == [] and s["sandbox_paths"]["read_write"] == []
    assert s["capabilities"]["personal_context_access"] is False
    # What the summary says is what the sandbox does.
    assert not fw.is_extended_path_allowed(str(dirs["a_ro"]), profile_name="agent_a")


def test_with_the_node_switch_on_the_summary_carries_no_reason(fw):
    assert fw.get_agent_permissions_summary("agent_a")["reason"] is None
