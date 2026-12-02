"""A Strata alias can run a looped adapter: `strata_loop_adapter` names a .safetensors
checkpoint the engine applies once per pass, `strata_loop_passes` how many passes it
takes (2..8; unset leaves the engine's own default, 2). Both compile to engine argv
with the other typed fields, before `extra_args`, so a flag written there still wins —
the start then says so in one line, as it does for the SSD tier's flags. The pinned
engine (Strata v0.2.20, engine 0.1.66) does not know `--loop-adapter`, so an adapter
without a Strata folder — an engine build of your own — is refused on save, and the
checkpoint is a path key, so one that is not on disk is refused too. Nothing here runs
an engine: a fake install in tmp_path, as test_strata_supervisor.
"""

import pytest

from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.strata_supervisor import STRATA_PATH_KEYS, strata_config_errors
from dpc_client_core.providers import StrataProvider, strata_provider
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from tests.test_strata_provider import _config
from tests.test_strata_supervisor import _install, _sup, _value


@pytest.fixture(autouse=True)
def _clean_supervisors():
    _ACTIVE_SUPERVISORS.clear()
    yield
    _ACTIVE_SUPERVISORS.clear()


@pytest.fixture
def home(tmp_path, monkeypatch):
    dpc = tmp_path / "dpc-home"
    dpc.mkdir()
    monkeypatch.setattr(base_mod, "DPC_HOME", dpc)
    return dpc


def _ckpt(tmp_path):
    ckpt = tmp_path / "looped-adapter.safetensors"
    ckpt.write_bytes(b"adapter")
    return ckpt


def _save(tmp_path, **extra):
    """A savable alias's config over an install of its own (the adapter needs one)."""
    return {"strata_install_dir": str(_install(tmp_path)), "strata_base_config": "strata-base.json",
            "conversation_cache_mib": 10240, **extra}


# --- the start config ----------------------------------------------------------------------


def test_both_fields_reach_the_engine_before_extra_args(tmp_path, home):
    ckpt = _ckpt(tmp_path)
    args = _sup(_install(tmp_path), strata_loop_adapter=str(ckpt), strata_loop_passes=4,
                extra_args=["--spec", "4"]).build_start_config(1)["args"]
    assert _value(args, "--loop-adapter") == str(ckpt)
    assert _value(args, "--loop-passes") == "4"
    assert args.count("--loop-adapter") == 1 and args.count("--loop-passes") == 1
    # Extra flags stay last and win over the fields above them.
    assert args[-2:] == ["--spec", "4"]
    assert args.index("--loop-passes") < args.index("--spec")


def test_the_adapter_without_passes_sends_only_loop_adapter(tmp_path, home):
    args = _sup(_install(tmp_path), strata_loop_adapter=str(_ckpt(tmp_path))).build_start_config(1)["args"]
    assert "--loop-adapter" in args and "--loop-passes" not in args


def test_no_keys_no_flags(tmp_path, home):
    args = _sup(_install(tmp_path)).build_start_config(1)["args"]
    assert "--loop-adapter" not in args and "--loop-passes" not in args


# --- the save's refusals -------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["4", 2.5, True, 1, 9, 0])
def test_passes_outside_the_engine_range_is_refused(tmp_path, bad):
    errors = [e for e in strata_config_errors(
        _save(tmp_path, strata_loop_adapter=str(_ckpt(tmp_path)), strata_loop_passes=bad))
              if e.startswith("strata_loop_passes")]
    assert errors == [f"strata_loop_passes: expected an integer 2..8, got {bad!r}"]


@pytest.mark.parametrize("good", [2, 8])
def test_the_range_ends_are_taken(tmp_path, good):
    assert strata_config_errors(_save(tmp_path, strata_loop_adapter=str(_ckpt(tmp_path)),
                                      strata_loop_passes=good)) == []


def test_passes_without_an_adapter_is_refused(tmp_path, home):
    want = "strata_loop_passes needs strata_loop_adapter: --loop-passes applies only when a looped adapter is set"
    base = tmp_path / "base.json"
    base.write_text("{}", encoding="utf-8")
    no_install = {"strata_base_config": str(base), "conversation_cache_mib": 10240, "strata_loop_passes": 4}
    for check_paths in (False, True):
        assert strata_config_errors(_save(tmp_path / f"with-{check_paths}", strata_loop_passes=4),
                                    check_paths=check_paths) == [want]
        assert strata_config_errors(_save(tmp_path / f"empty-{check_paths}", strata_loop_adapter="",
                                          strata_loop_passes=4),
                                    check_paths=check_paths) == [want]
        assert strata_config_errors(no_install, check_paths=check_paths) == [want]
    assert strata_config_errors(_save(tmp_path / "ws", strata_loop_adapter="   ", strata_loop_passes=4)) == [want]
    args = _sup(_install(tmp_path / "build"), strata_loop_passes=4).build_start_config(1)["args"]
    assert "--loop-passes" not in args and "--loop-adapter" not in args


def test_the_checkpoint_is_a_path_key_checked_on_save(tmp_path):
    assert "strata_loop_adapter" in STRATA_PATH_KEYS
    assert "strata_loop_passes" not in STRATA_PATH_KEYS
    missing = _save(tmp_path / "a", strata_loop_adapter=str(tmp_path / "nope.safetensors"))
    (error,) = [e for e in strata_config_errors(missing, check_paths=True)
                if e.startswith("strata_loop_adapter:")]
    assert "does not exist" in error
    assert strata_config_errors(_save(tmp_path / "b", strata_loop_adapter=str(_ckpt(tmp_path))),
                                check_paths=True) == []


def test_a_folder_as_the_adapter_is_refused_on_save(tmp_path):
    errors = strata_config_errors(_save(tmp_path, strata_loop_adapter=str(tmp_path)), check_paths=True)
    assert errors == [f"strata_loop_adapter: {tmp_path} exists and is not a file"]


def test_the_adapter_without_a_strata_folder_is_refused(tmp_path):
    # The pin's engine does not know --loop-adapter; only an own install runs a build
    # that does. Refused on save and on load alike: no disk or machine is read.
    config = {"strata_base_config": "strata-base.json", "conversation_cache_mib": 10240,
              "strata_loop_adapter": str(_ckpt(tmp_path))}
    for check_paths in (False, True):
        (error,) = [e for e in strata_config_errors(config, check_paths=check_paths)
                    if e.startswith("strata_loop_adapter needs")]
        assert "strata_install_dir" in error and "--loop-adapter" in error


def test_loop_keys_decide_a_restart_and_reload_restarts_on_change(tmp_path, home):
    assert "strata_loop_adapter" in strata_provider._STRATA_FLAG_KEYS
    assert "strata_loop_passes" in strata_provider._STRATA_FLAG_KEYS
    assert "strata_loop_adapter" in STRATA_PATH_KEYS
    assert "strata_loop_passes" not in STRATA_PATH_KEYS

    root = _install(tmp_path)
    ckpt1 = _ckpt(tmp_path)
    ckpt2 = tmp_path / "looped-adapter-2.safetensors"
    ckpt2.write_bytes(b"adapter2")

    first = StrataProvider("flash", _config(root, strata_loop_adapter=str(ckpt1), strata_loop_passes=4))
    first.supervisor.props = {"x": 1}
    same = StrataProvider("flash", _config(root, strata_loop_adapter=str(ckpt1), strata_loop_passes=4))
    assert same.supervisor is first.supervisor

    other_passes = StrataProvider("flash", _config(root, strata_loop_adapter=str(ckpt1), strata_loop_passes=6))
    assert other_passes.supervisor is not first.supervisor

    other_adapter = StrataProvider("flash", _config(root, strata_loop_adapter=str(ckpt2), strata_loop_passes=6))
    assert other_adapter.supervisor is not other_passes.supervisor


# --- an extra_args flag that overrides a field is said -------------------------------------


@pytest.mark.parametrize("tokens,said", [
    (["--loop-passes", "6"], "extra_args carries --loop-passes"),
    (["--loop-passes=6"], "extra_args carries --loop-passes"),
    (["--loop-adapter", "D:/other.safetensors"], "extra_args carries --loop-adapter"),
    (["--loop-adapter=D:/other.safetensors"], "extra_args carries --loop-adapter"),
    (["--loop-adapter", "D:/other.safetensors", "--loop-passes", "6"],
     "extra_args carries --loop-adapter and --loop-passes"),
])
def test_a_start_with_an_overriding_extra_flag_says_so(tmp_path, home, caplog, tokens, said):
    sup = _sup(_install(tmp_path), strata_loop_adapter=str(_ckpt(tmp_path)), extra_args=tokens)
    with caplog.at_level("WARNING", logger="dpc_client_core.managers.strata_supervisor"):
        sup.write_start_config(1)
    assert said in caplog.text
    assert "strata_loop_adapter / strata_loop_passes" in caplog.text


def test_a_start_without_an_overriding_extra_flag_stays_silent(tmp_path, home, caplog):
    sup = _sup(_install(tmp_path), strata_loop_adapter=str(_ckpt(tmp_path)), strata_loop_passes=3)
    with caplog.at_level("WARNING", logger="dpc_client_core.managers.strata_supervisor"):
        sup.write_start_config(1)
    assert "extra_args carries --loop" not in caplog.text
