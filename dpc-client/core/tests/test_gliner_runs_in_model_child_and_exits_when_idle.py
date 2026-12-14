"""ADR-055 S3: with `[background_models] model_child` on, GLiNER runs in a model child that exits
when idle; small work in a CPU child that never sees the card, a stint in a card child that exits
when the stint ends or an owner asks for the card.

Every child here runs `tests/_fake_gliner_child_handler.py` (stdlib only, no model); the real
handler is tested in-process with a fake `gliner` module. No GPU.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import configparser
import logging
import os
import subprocess
import sys
import contextlib
import time
import types
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import gliner_model_child as gmc
from dpc_client_core.dpc_agent import knowledge_graph as kg
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.background_model_lease import BackgroundModelLease
from dpc_client_core.model_child import gliner_handler
from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildNotCachedError,
)
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.service import CoreService
from dpc_client_core.settings import _SEEDED_KEYS, Settings

from tests._card_lease_helpers import fast, holding, nothing_left, until, waiting, whisper  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_ROOT = Path(__file__).resolve().parents[1]
HANDLER_SPEC = "tests._fake_gliner_child_handler:handle"
HOLDER = "ner:gliner"
PASS_BOUND = 60
#: 40 texts x 0.5 s of CPU each = 20 s, above 10 s + the card child's 9.5 s start: worth the card.
STINT = 40
#: 30 texts = 15 s: worth the card in-process (>= 10 s), not once the card child's start counts.
BELOW_THE_START = 30


def _pid_exists(pid) -> bool:
    import psutil

    if pid is None:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def texts(n, marker=""):
    return [{"source_id": f"doc-{i}", "text": f"Ada Lovelace wrote the first program, note {i}. {marker}"}
            for i in range(n)]


def extract(device, items):
    graph = SimpleNamespace(_gliner_device=device)
    return kg.KnowledgeGraph.extract_entities_gliner(graph, items)


def devices(found):
    return [e["entity"].split("@")[1] for e in found if e["entity"].startswith("Ada@")]


def pids(found):
    return [int(e["entity"].split("@")[2]) for e in found if e["entity"].startswith("Ada@")]


def loads(path: Path):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [line for line in lines if line.startswith("load ")]


def text_lengths(path: Path):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [int(line.split()[1]) for line in lines if line.startswith("text ")]


def wait_until(condition, bound=10.0):
    deadline = time.monotonic() + bound
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


class FakeGLiNER:
    """The in-process model, for the paths that must stay as they were."""

    def __init__(self):
        self.predicted = 0

    def to(self, device):
        return self

    def predict_entities(self, text, labels, threshold=0.5):
        self.predicted += 1
        return [{"text": "Ada Lovelace", "label": "person", "score": 0.9}]


@pytest.fixture
def in_process_gliner(monkeypatch):
    made = {}

    class GLiNER:
        @staticmethod
        def from_pretrained(name, **_kwargs):
            made["model"] = FakeGLiNER()
            return made["model"]

    module = types.ModuleType("gliner")
    module.GLiNER = GLiNER
    monkeypatch.setitem(sys.modules, "gliner", module)
    from dpc_client_core.dpc_agent import memory
    monkeypatch.setattr(memory, "_release_device_memory", lambda: None)
    for name, value in (("_GLINER_MODEL", None), ("_GLINER_DEVICE", None), ("_GLINER_GATED", False),
                        ("_GLINER_CARD", None)):
        monkeypatch.setattr(kg, name, value)
    monkeypatch.setattr(kg, "_gliner_idle_unload_fn", None)
    return made


@pytest.fixture
def child_mode(monkeypatch, tmp_path):
    """The switch on, the fake handler in every child, module state fresh; children stopped after."""
    state = {"on": True, "idle": 30.0}
    monkeypatch.setattr(gmc, "HANDLER", HANDLER_SPEC)
    monkeypatch.setattr(gmc, "_child_overrides", {"log_dir": tmp_path / "logs", "stop_grace_s": 0.5})
    monkeypatch.setattr(gmc, "_model_child_source", lambda: state["on"])
    monkeypatch.setattr(gmc, "_child_idle_source", lambda: state["idle"])
    monkeypatch.setattr(gmc, "_circuit_open_listener", None)
    monkeypatch.setattr(gmc, "_model_is_cached", lambda: True)
    monkeypatch.setattr(gmc, "_gliner_installed", lambda: True)
    monkeypatch.setattr(gmc, "_card_seen", lambda: False)
    for name, value in (("_STEADY", None), ("_STEADY_DEVICE", None), ("_CARD_CHILD", None), ("_CARD", None),
                        ("_ACTIVE", 0), ("_STOP_WHEN_IDLE", None), ("_SHUTTING_DOWN", False),
                        ("_NO_CARD", False), ("_CARD_SEEN", None)):
        monkeypatch.setattr(gmc, name, value)
    for name, value in (("_GLINER_MODEL", None), ("_GLINER_DEVICE", None), ("_GLINER_GATED", False),
                        ("_GLINER_CARD", None)):
        monkeypatch.setattr(kg, name, value)
    log_file = tmp_path / "loads.txt"
    monkeypatch.setenv("DPC_FAKE_GLINER_LOG", str(log_file))
    monkeypatch.delenv("DPC_FAKE_GLINER_MODE", raising=False)
    monkeypatch.delenv("DPC_FAKE_GLINER_SLOW_S", raising=False)
    monkeypatch.delenv("DPC_FAKE_GLINER_LOAD_S", raising=False)
    monkeypatch.delenv("DPC_FAKE_GLINER_NOTE_TEXT", raising=False)
    monkeypatch.setattr(gmc, "_ANSWERED", weakref.WeakKeyDictionary())
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", f"{CORE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(CORE_ROOT))
    yield SimpleNamespace(state=state, loads=log_file, logs=tmp_path / "logs")
    for child in (gmc._CARD_CHILD, gmc._STEADY):
        if child is not None:
            child.stop(stop_kind="swap", force=True)


# -- isolation, settings, docs ---------------------------------------------------------------


def test_the_gliner_handler_imports_only_stdlib_in_a_fresh_process():
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{CORE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(CORE_ROOT)
    code = (
        "import json, sys; "
        "from dpc_client_core.model_child import gliner_handler; "
        "bad = [m for m in ('torch', 'transformers', 'gliner', "
        "'dpc_client_core.providers', 'dpc_client_core.dpc_agent', "
        "'dpc_client_core.settings', 'dpc_client_core.service') if m in sys.modules]; "
        "print(json.dumps(bad))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                          timeout=30, check=True)
    assert proc.stdout.strip() == "[]"


def test_gliner_idle_s_is_seeded_read_and_documented(tmp_path):
    assert _SEEDED_KEYS[("background_models", "gliner_idle_s")][0] == "30"
    fresh = Settings(tmp_path / "fresh")
    assert fresh.get_background_models_gliner_idle_s() == 30.0
    parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
    parser.read(tmp_path / "fresh" / "config.ini", encoding="utf-8")
    assert parser["background_models"]["gliner_idle_s"] == "30"

    # A config.ini written before the key gets it; 0 means never; an unreadable value falls back.
    old = tmp_path / "old"
    old.mkdir()
    (old / "config.ini").write_text("[hub]\nurl = http://localhost:8000\n", encoding="utf-8")
    s_old = Settings(old)
    assert s_old.get_background_models_gliner_idle_s() == 30.0
    s_old.set("background_models", "gliner_idle_s", "0")
    assert s_old.get_background_models_gliner_idle_s() == 0.0
    s_old.set("background_models", "gliner_idle_s", "-5")
    assert s_old.get_background_models_gliner_idle_s() == 0.0
    s_old.set("background_models", "gliner_idle_s", "soon")
    assert s_old.get_background_models_gliner_idle_s() == 30.0

    cfg_doc = (REPO_ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
    assert "gliner_idle_s" in cfg_doc
    sys.path.insert(0, str(REPO_ROOT / "tools"))
    try:
        import config_reference

        saved_argv = list(sys.argv)
        try:
            sys.argv = ["config_reference.py", "--check"]
            assert config_reference.main() == 0
        finally:
            sys.argv = saved_argv
    finally:
        sys.path.pop(0)


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


@pytest.fixture
def host(monkeypatch, tmp_path):
    from dpc_client_core.background_models_service import BackgroundModelsService

    monkeypatch.setenv("DPC_HOME", str(tmp_path / "home"))
    service = BackgroundModelsService(settings=Settings(tmp_path / "home"), local_api=_Api())
    return SimpleNamespace(background_models_service=service)


@pytest.mark.asyncio
async def test_the_form_saves_gliner_idle_s_and_refuses_a_bad_value_with_its_key(host, tmp_path):
    out = await CoreService.save_background_model_config(host, config={"gliner_idle_s": 45})
    assert out["status"] == "success"
    assert Settings(tmp_path / "home").get_background_models_gliner_idle_s() == 45.0
    got = await CoreService.get_background_model_config(host)
    assert got["gliner_idle_s"] == 45.0
    out = await CoreService.save_background_model_config(host, config={"gliner_idle_s": "0"})
    assert out["status"] == "success" and Settings(tmp_path / "home").get("background_models", "gliner_idle_s") == "0"

    before = (tmp_path / "home" / "config.ini").read_bytes()
    for bad in ("", "  ", "abc", -1, True, None, float("inf")):
        out = await CoreService.save_background_model_config(
            host, config={"model_child": True, "gliner_idle_s": bad})
        assert out["status"] == "error" and "gliner_idle_s" in out["message"], bad
        assert (tmp_path / "home" / "config.ini").read_bytes() == before, "the valid neighbour was not written"


def test_the_worth_rule_counts_the_card_childs_start():
    def lease(start_s):
        return BackgroundModelLease(
            "test:worth", kind="ner", engine="gliner", display="t", vram_mib=None,
            to_gpu=lambda: None, to_cpu=lambda: None,
            gpu_s_per_item=0.1, cpu_s_per_item=0.5, move_s=1.0, start_s=start_s)

    child = lease(gmc.CARD_CHILD_START_S)
    assert not child.worth_the_card(38) and child.worth_the_card(39)
    assert child.expected_s(10) == pytest.approx(10 * 0.1 + 2 * 1.0 + 9.5)
    in_process = lease(0.0)
    assert not in_process.worth_the_card(19) and in_process.worth_the_card(20)
    assert in_process.expected_s(10) == pytest.approx(10 * 0.1 + 2 * 1.0)
    assert not lease(-3.0).worth_the_card(19), "a negative start counts as none"


# -- the real handler, in-process ------------------------------------------------------------


@pytest.fixture
def handler_state(monkeypatch):
    monkeypatch.setattr(gliner_handler, "_STATE", gliner_handler._GlinerState())
    return gliner_handler


def _fake_gliner_module(monkeypatch, from_pretrained):
    module = types.ModuleType("gliner")
    module.GLiNER = SimpleNamespace(from_pretrained=from_pretrained)
    monkeypatch.setitem(sys.modules, "gliner", module)


def test_the_handler_maps_a_cache_miss_to_not_cached_and_another_os_error_to_load_failed(
        handler_state, monkeypatch):
    def missing(name, **kwargs):
        assert kwargs == {"local_files_only": True}
        raise OSError("We could not connect and local_files_only=True; cannot find the requested files")

    _fake_gliner_module(monkeypatch, missing)
    with pytest.raises(ChildNotCachedError) as caught:
        handler_state.handle("load", {"model_name": kg.GLINER_MODEL_NAME, "device": "cpu"}, b"")
    assert caught.value.details["stage"] == "load"
    assert caught.value.model_name == kg.GLINER_MODEL_NAME

    def broken(name, **kwargs):
        raise OSError("permission denied reading model.safetensors")

    _fake_gliner_module(monkeypatch, broken)
    with pytest.raises(ChildLoadError) as caught:
        handler_state.handle("load", {"model_name": kg.GLINER_MODEL_NAME, "device": "cpu"}, b"")
    assert caught.value.details["stage"] == "load"
    assert handler_state._STATE.model is None


def test_the_handler_refuses_a_second_model_and_answers_plain_json(handler_state, monkeypatch):
    class Model:
        def to(self, device):
            return self

        def predict_entities(self, text, labels, threshold=0.5):
            assert len(text) <= 10 and labels == ["person"] and threshold == 0.7
            return [{"text": "Ada", "label": "person", "score": 0.875, "start": 0, "end": 3}, "junk"]

    _fake_gliner_module(monkeypatch, lambda name, **kw: Model())
    reply, _ = handler_state.handle(
        "predict", {"model_name": "m", "device": "cpu", "text": "Ada Lovelace was here",
                    "labels": ["person"], "threshold": 0.7, "max_len": 10}, b"")
    assert reply["entities"] == [{"text": "Ada", "label": "person", "score": 0.875}]
    assert reply["device"] == "cpu" and "load_s" in reply
    again, _ = handler_state.handle("load", {"model_name": "m", "device": "cpu"}, b"")
    assert again["already_loaded"] is True
    with pytest.raises(ChildInvalidRequestError):
        handler_state.handle("load", {"model_name": "m", "device": "cuda"}, b"")
    with pytest.raises(ChildInvalidRequestError):
        handler_state.handle("load", {"model_name": "other", "device": "cpu"}, b"")


# -- the switch -----------------------------------------------------------------------------


def test_the_switch_off_keeps_the_in_process_path(child_mode, in_process_gliner, caplog):
    child_mode.state["on"] = False
    found = extract("cpu", texts(3))
    assert [e["entity"] for e in found] == ["Ada Lovelace"] * 3
    assert in_process_gliner["model"].predicted == 3 and kg._GLINER_MODEL is in_process_gliner["model"]
    assert gmc._STEADY is None and loads(child_mode.loads) == []

    # Neighbour: a switch that cannot be read is off, said at WARNING.
    def broken():
        raise RuntimeError("config.ini is locked")

    gmc._model_child_source = broken
    caplog.set_level(logging.WARNING)
    found = extract("cpu", texts(2))
    assert len(found) == 2 and gmc._STEADY is None
    assert any("model_child is unreadable" in r.getMessage() for r in caplog.records)


def test_switching_on_drops_the_in_process_model_and_switching_off_stops_the_child(
        child_mode, in_process_gliner):
    child_mode.state["on"] = False
    extract("cpu", texts(1))
    assert kg._GLINER_MODEL is not None

    child_mode.state["on"] = True
    found = extract("cpu", texts(2))
    assert devices(found) == ["cpu", "cpu"]
    assert kg._GLINER_MODEL is None, "one model: the in-process copy went"
    pid = pids(found)[0]
    assert _pid_exists(pid)

    child_mode.state["on"] = False
    found = extract("cpu", texts(1))
    assert [e["entity"] for e in found] == ["Ada Lovelace"]
    assert not gmc._STEADY.is_running and wait_until(lambda: not _pid_exists(pid))


# -- the CPU child --------------------------------------------------------------------------


def test_the_first_call_starts_a_cpu_child_that_never_sees_the_card(child_mode, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    found = extract("cpu", texts(3))
    assert devices(found) == ["cpu"] * 3
    assert len(set(pids(found))) == 1
    assert [e["source_id"] for e in found] == ["doc-0", "doc-1", "doc-2"]
    assert all(e["entity"] != "x" for e in found), "a one-letter entity is dropped as in-process"
    # The reported pid is the interpreter's; on Windows the venv's python.exe may be a launcher
    # with its own pid (ADR-055 D6), which is the one the supervisor and the registry hold.
    pid = pids(found)[0]
    assert gmc._STEADY.is_running and pid != os.getpid()
    reply, _ = gmc._STEADY.call("ping")
    assert reply["pid"] == pid and reply["cuda_visible_devices"] == "-1"
    assert loads(child_mode.loads) == [f"load {pid} cpu -1"]
    rows = kg.loaded_gliner_models()
    assert rows == [{"kind": "gliner", "name": kg.GLINER_MODEL_NAME, "model": kg.GLINER_MODEL_NAME,
                     "location": "ram", "device": "cpu", "in_process": False, "ram_mb": None,
                     "vram_mib": None, "pid": gmc._STEADY.pid}]


def test_a_single_text_on_a_gated_node_never_asks_the_card_and_runs_in_the_cpu_child(
        child_mode, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    asked = []
    monkeypatch.setattr(gmc, "_card_child_up", lambda: asked.append(1))
    found = extract("cuda", texts(1))
    assert devices(found) == ["cpu"] and asked == []
    assert loads(child_mode.loads)[0].endswith(" cpu -1")


def test_a_cheap_call_starts_no_child(child_mode):
    assert extract("cpu", [{"source_id": "s", "text": "too short"}]) == []
    assert gmc._STEADY is None and loads(child_mode.loads) == []


def test_the_cpu_child_exits_after_its_idle_time(child_mode):
    child_mode.state["idle"] = 0.3
    found = extract("cpu", texts(2))
    pid = pids(found)[0]
    assert wait_until(lambda: not gmc._STEADY.is_running, 10)
    assert wait_until(lambda: not _pid_exists(pid), 10)
    assert kg.loaded_gliner_models() == []

    # The next call starts a fresh child.
    again = extract("cpu", texts(1))
    assert pids(again)[0] != pid


def test_idle_zero_keeps_the_child_and_a_changed_idle_holds_from_the_next_pass(child_mode):
    child_mode.state["idle"] = 0
    pid = pids(extract("cpu", texts(1)))[0]
    time.sleep(0.6)
    assert gmc._STEADY.is_running and gmc._STEADY.call("ping")[0]["pid"] == pid

    child_mode.state["idle"] = 0.3
    assert pids(extract("cpu", texts(1)))[0] == pid
    assert wait_until(lambda: not gmc._STEADY.is_running, 10)


# -- a dead child -----------------------------------------------------------------------------


def test_a_dead_cpu_child_is_logged_at_warning_and_started_again(child_mode, caplog):
    caplog.set_level(logging.WARNING)
    items = texts(3)
    items[1]["text"] += " MODE__crash"
    found = extract("cpu", items)
    assert [e["source_id"] for e in found] == ["doc-0", "doc-2"]
    first, second = pids(found)
    assert first != second, "the next text started a new child"
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("died" in m and "doc-1" in m for m in warnings)
    assert any("died unexpectedly" in m for m in warnings), "the supervisor's line with the log tail"


def test_a_child_dead_on_the_last_text_is_started_again_by_the_next_pass(child_mode, caplog):
    caplog.set_level(logging.WARNING)
    items = texts(2)
    items[1]["text"] += " MODE__crash"
    found = extract("cpu", items)
    assert [e["source_id"] for e in found] == ["doc-0"]
    dead = pids(found)[0]
    assert wait_until(lambda: not _pid_exists(dead))
    again = extract("cpu", texts(2))
    assert len(again) == 2 and pids(again)[0] != dead


def test_three_deaths_pause_the_child_and_tell_the_owner(child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    told = []
    monkeypatch.setattr(gmc, "_circuit_open_listener", lambda *args: told.append(args))
    gmc._child_overrides["max_deaths"] = 2
    items = texts(4)
    items[0]["text"] += " MODE__crash"
    items[1]["text"] += " MODE__crash"
    found = extract("cpu", items)
    assert found == []
    assert wait_until(lambda: told), "the notice is sent from the reader thread"
    assert [args[:2] for args in told] == [("gliner:cpu", 2)]
    assert any("paused" in r.getMessage() and "2 of 4" in r.getMessage() for r in caplog.records)


def test_a_timed_out_call_stops_the_child_and_the_next_text_gets_a_new_one(child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(gmc, "PREDICT_TIMEOUT_S", 0.5)
    monkeypatch.setenv("DPC_FAKE_GLINER_SLOW_S", "5")
    items = texts(3)
    items[1]["text"] += " MODE__slow"
    found = extract("cpu", items)
    assert [e["source_id"] for e in found] == ["doc-0", "doc-2"]
    first, second = pids(found)
    assert first != second and wait_until(lambda: not _pid_exists(first))
    assert any("timed out" in r.getMessage() and "doc-1" in r.getMessage() for r in caplog.records)


def test_a_failed_prediction_stays_at_debug_and_the_pass_goes_on(child_mode, caplog):
    caplog.set_level(logging.DEBUG, logger=gmc.log.name)
    items = texts(3)
    items[1]["text"] += " MODE__fail"
    found = extract("cpu", items)
    assert [e["source_id"] for e in found] == ["doc-0", "doc-2"]
    assert len(set(pids(found))) == 1, "an error reply is not a death"
    failed = [r for r in caplog.records if "doc-1" in r.getMessage()]
    assert failed and all(r.levelno == logging.DEBUG for r in failed)


# -- the download consent and a failed load ---------------------------------------------------


def test_a_model_not_on_disk_asks_for_consent_without_starting_a_child(child_mode, monkeypatch):
    monkeypatch.setattr(gmc, "_model_is_cached", lambda: False)
    with pytest.raises(ModelNotCachedError) as caught:
        extract("cpu", texts(3))
    assert caught.value.model_name == kg.GLINER_MODEL_NAME
    assert gmc._STEADY is None and loads(child_mode.loads) == []


def test_a_child_that_finds_the_model_missing_asks_for_consent_and_exits(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_GLINER_MODE", "not_cached")
    with pytest.raises(ModelNotCachedError) as caught:
        extract("cpu", texts(3))
    assert caught.value.model_name == kg.GLINER_MODEL_NAME
    assert not gmc._STEADY.is_running, "a failed load leaves no child behind"


@pytest.mark.parametrize("mode, words", [("load_failed", "did not load"), ("oom_load", "out of memory")])
def test_a_failed_load_raises_for_the_sleep_log_and_leaves_no_child(child_mode, monkeypatch, mode, words):
    monkeypatch.setenv("DPC_FAKE_GLINER_MODE", mode)
    with pytest.raises(RuntimeError, match=words):
        extract("cpu", texts(2))
    assert not gmc._STEADY.is_running


def test_a_child_without_the_extra_answers_nothing_and_exits(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_GLINER_MODE", "missing_extra")
    assert extract("cpu", texts(2)) == []
    assert not gmc._STEADY.is_running


# -- cancel, switch-off and shutdown never cut a sibling -----------------------------------------


@pytest.mark.asyncio
async def test_cancelling_one_pass_leaves_the_child_serving_its_sibling(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_GLINER_SLOW_S", "0.1")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        loop = asyncio.get_running_loop()
        fut_a = loop.run_in_executor(pool, extract, "cpu", texts(5, "MODE__slow"))
        fut_b = loop.run_in_executor(pool, extract, "cpu", texts(5, "MODE__slow"))
        await until(lambda: gmc._STEADY is not None and gmc._STEADY.is_running, 20)
        supervised = gmc._STEADY.pid
        fut_a.cancel()
        found_b = await asyncio.wait_for(fut_b, PASS_BOUND)
        assert len(found_b) == 5 and len(set(pids(found_b))) == 1
        assert gmc._STEADY.is_running and gmc._STEADY.pid == supervised, "the same child, never killed"
    finally:
        pool.shutdown(wait=True)
    assert gmc._ACTIVE == 0 and gmc._STEADY.pid == supervised


def test_switching_off_mid_pass_waits_for_the_pass_then_stops_the_child(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_GLINER_SLOW_S", "0.1")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        running = pool.submit(extract, "cpu", texts(6, "MODE__slow"))
        assert wait_until(lambda: gmc._STEADY is not None and gmc._STEADY.is_running, 20)
        assert gmc.stop_children_when_idle("test: switched off") is False, "deferred, a pass runs"
        assert gmc._STEADY.is_running
        found = running.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    assert len(found) == 6 and len(set(pids(found))) == 1, "no text failed, no restart"
    assert wait_until(lambda: not _pid_exists(pids(found)[0]))
    assert not gmc._STEADY.is_running
    assert gmc._STOP_WHEN_IDLE is None


@pytest.mark.asyncio
async def test_saving_the_switch_off_stops_the_child_and_saving_it_on_keeps_it(child_mode, host):
    pid = pids(await asyncio.to_thread(extract, "cpu", texts(1)))[0]
    out = await CoreService.save_background_model_config(host, config={"model_child": True})
    assert out["status"] == "success"
    await asyncio.sleep(0.3)
    assert gmc._STEADY.is_running, "a save that keeps the switch on keeps the child"

    out = await CoreService.save_background_model_config(host, config={"model_child": False})
    assert out["status"] == "success"
    await until(lambda: not gmc._STEADY.is_running, 10)
    assert wait_until(lambda: not _pid_exists(pid))


def test_shutdown_stops_the_children(child_mode):
    pid = pids(extract("cpu", texts(1)))[0]
    kg.shutdown_unload_gliner_model()
    assert not gmc._STEADY.is_running and wait_until(lambda: not _pid_exists(pid))
    assert gmc._SHUTTING_DOWN is False


# -- the card child -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_stint_starts_a_card_child_that_exits_when_the_stint_ends(child_mode, fast, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    seen = {}
    real = gmc._call_predict

    def spy(child, device, text, entity_types):
        if device == "cuda" and "pid" not in seen:
            seen["pid"] = child.pid
            seen["uses"] = [u.what for u in card_lease.lease_named(HOLDER)._uses]
        return real(child, device, text, entity_types)

    monkeypatch.setattr(gmc, "_call_predict", spy)
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    lease = card_lease.lease_named(HOLDER)
    await until(lambda: not lease.granted, 10)
    assert devices(found) == ["cuda"] * STINT
    card_pid = pids(found)[0]
    assert set(pids(found)) == {card_pid}
    assert seen["uses"] == ["entity extraction"]
    assert not gmc._CARD_CHILD.is_running and not _pid_exists(seen["pid"]), "exit is the proof"
    assert not _pid_exists(card_pid)
    assert not gmc._STEADY.is_running, "the CPU child was never needed"
    assert loads(child_mode.loads) == [f"load {card_pid} cuda 0"], "the card child sees the card"
    assert gmc._CARD._gpu_s_per_item < kg._GLINER_GPU_S_PER_TEXT, "card calls that ran are measured"
    assert holding() == []
    await nothing_left()


@pytest.mark.asyncio
async def test_a_batch_that_does_not_repay_the_card_childs_start_stays_on_the_cpu(
        child_mode, fast, monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    asked = []
    monkeypatch.setattr(gmc, "_card_child_up", lambda: asked.append(1))
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(BELOW_THE_START)), PASS_BOUND)
    assert devices(found) == ["cpu"] * BELOW_THE_START and asked == []
    assert holding() == [] and waiting() == []


@pytest.mark.asyncio
async def test_an_owner_request_mid_stint_stops_the_card_child_at_once(child_mode, fast, monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    loop = asyncio.get_running_loop()
    w = whisper()
    dictation = {}
    real = gmc._call_predict

    async def dictate():
        async with w.lease.use("dictation", wait_s=PASS_BOUND):
            dictation["holding"] = holding()
            dictation["card_child_running"] = gmc._CARD_CHILD.is_running

    def spy(child, device, text, entity_types):
        out = real(child, device, text, entity_types)
        if device == "cuda" and "task" not in dictation:
            dictation["card_pid"] = child.pid
            # An owner's dictation arrives while the first text is on the card.
            dictation["task"] = asyncio.run_coroutine_threadsafe(dictate(), loop)
            wait_until(lambda: waiting() == ["whisper:turbo"], 5)
        return out

    monkeypatch.setattr(gmc, "_call_predict", spy)
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    await asyncio.wait_for(asyncio.wrap_future(dictation["task"]), PASS_BOUND)
    got = devices(found)
    assert len(got) == STINT and got[0] == "cuda" and set(got[1:]) == {"cpu"}
    assert dictation["holding"] == ["whisper:turbo"]
    assert dictation["card_child_running"] is False, "gone before the owner got the card"
    assert not _pid_exists(dictation["card_pid"])
    await nothing_left()


@pytest.mark.asyncio
async def test_a_card_child_that_dies_releases_the_lease_and_the_pass_ends_on_the_cpu(
        child_mode, fast, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("DPC_FAKE_GLINER_MODE", "crash_on_card")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    assert devices(found) == ["cpu"] * STINT, "the text that killed it is tried again on the CPU"
    assert gmc._CARD._gpu_s_per_item == kg._GLINER_GPU_S_PER_TEXT, \
        "the dead child's wait and the CPU retry are not a card figure"
    lease = card_lease.lease_named(HOLDER)
    await until(lambda: not lease.granted, 10)
    assert holding() == []
    assert any("card child failed" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("load_s,bound_s,on_card", [(1.5, 0.5, False), (0.3, 5.0, True)])
async def test_a_card_load_past_its_own_bound_ends_the_stint_and_one_in_time_says_how_long_it_took(
        child_mode, fast, monkeypatch, caplog, load_s, bound_s, on_card):
    # Zcode #154: the load runs inside the granted use, so an owner who asks for the card waits for
    # it; its own bound keeps that wait short.
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("DPC_FAKE_GLINER_LOAD_S", str(load_s))
    monkeypatch.setattr(gmc, "CARD_LOAD_TIMEOUT_S", bound_s)
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    lease = card_lease.lease_named(HOLDER)
    await until(lambda: not lease.granted, 10)
    assert holding() == []
    said = [r.getMessage() for r in caplog.records]
    if on_card:
        assert devices(found)[0] == "cuda"
        assert any("start and load" in m for m in said), said
    else:
        assert devices(found) == ["cpu"] * STINT
        assert not gmc._CARD_CHILD.is_running
        assert any("did not load within" in r.getMessage() for r in caplog.records
                   if r.levelno == logging.WARNING)
    await nothing_left()


def test_the_auto_guess_is_said_once_with_its_reason(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(gmc, "_CARD_SEEN", None)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    assert gmc._card_seen() is False and gmc._card_seen() is False
    said = [r.getMessage() for r in caplog.records if "auto device" in r.getMessage()]
    assert said == ["GLiNER: auto device stays on the CPU (CUDA_VISIBLE_DEVICES hides the card)"]


@pytest.mark.asyncio
async def test_a_card_child_that_finds_no_card_keeps_gliner_on_the_cpu(child_mode, fast, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_GLINER_MODE", "no_cuda")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    found = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    assert devices(found) == ["cpu"] * STINT
    assert gmc._NO_CARD is True and not gmc._CARD_CHILD.is_running

    asked = []
    monkeypatch.setattr(gmc, "_card_child_up", lambda: asked.append(1))
    again = await asyncio.wait_for(asyncio.to_thread(extract, "cuda", texts(STINT)), PASS_BOUND)
    assert devices(again) == ["cpu"] * STINT and asked == [], "the next pass does not try the card again"
    await nothing_left()


def test_auto_follows_the_card_guess_and_cpu_never_gates(child_mode, monkeypatch):
    monkeypatch.setattr(gmc, "_card_seen", lambda: True)
    assert gmc._route("auto") == ("cpu", True)
    assert gmc._route(None) == ("cpu", True)
    assert gmc._route("cuda") == ("cpu", True)
    assert gmc._route("cpu") == ("cpu", False)
    monkeypatch.setattr(gmc, "_card_seen", lambda: False)
    assert gmc._route("auto") == ("cpu", False)
    monkeypatch.setattr(gmc, "_NO_CARD", True)
    assert gmc._route("cuda") == ("cpu", False)


def test_the_card_guess_reads_a_hidden_card_without_importing_torch(monkeypatch):
    monkeypatch.setattr(gmc, "_CARD_SEEN", None)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "-1")
    assert gmc._card_seen() is False
    monkeypatch.setattr(gmc, "_CARD_SEEN", None)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert gmc._card_seen() is False


# -- review of c8fc7df4: each finding, its input and a neighbouring one --------------------------


class _Released:
    def __init__(self):
        self.why = []

    def release(self, why):
        self.why.append(why)


def _card_lease_on_the_card(monkeypatch):
    monkeypatch.setattr(card_lease, "an_owner_waits_for_the_card", lambda lease=None: False)
    lease = BackgroundModelLease(
        "test:measure", kind="ner", engine="gliner", display="t", vram_mib=None,
        to_gpu=lambda: None, to_cpu=lambda: None,
        gpu_s_per_item=0.1, cpu_s_per_item=0.5, move_s=1.0, start_s=9.5)
    lease._lease = _Released()
    lease._held = contextlib.ExitStack()
    lease._on_gpu = True
    return lease


def test_a_let_go_inside_a_card_compute_leaves_the_card_figure_alone(monkeypatch):
    """Finding 1: a dead or hung card child's wait, and the CPU retry after it, are no card time."""
    lease = _card_lease_on_the_card(monkeypatch)
    with lease.compute(1) as device:
        assert device == "cuda"
        time.sleep(0.2)
        lease.let_go("the card child died")
        time.sleep(0.1)
    assert lease._gpu_s_per_item == 0.1
    assert lease._lease.why == ["the card child died"] and not lease.on_gpu
    assert lease._eta() is None


def test_a_card_compute_that_ends_on_the_card_is_still_measured(monkeypatch):
    lease = _card_lease_on_the_card(monkeypatch)
    with lease.compute(1):
        time.sleep(0.2)
    # Half the old figure, half the new (at least 0.2 s, less one 15.6 ms Windows tick).
    assert lease._gpu_s_per_item > 0.14


def test_a_text_queued_behind_the_first_load_waits_for_that_load(child_mode, monkeypatch):
    """Finding 2: the sibling's call was given the predict time alone while the load still ran."""
    monkeypatch.setattr(gmc, "PREDICT_TIMEOUT_S", 0.5)
    monkeypatch.setenv("DPC_FAKE_GLINER_LOAD_S", "1.5")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        first = pool.submit(extract, "cpu", texts(1))
        assert wait_until(lambda: gmc._STEADY is not None and gmc._STEADY.is_running, 20)
        second = pool.submit(extract, "cpu", texts(1))
        found = first.result(timeout=PASS_BOUND) + second.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    assert len(found) == 2 and len(set(pids(found))) == 1, "no text lost, no restart"
    assert len(loads(child_mode.loads)) == 1


def test_once_the_child_answered_a_hung_call_still_times_out_at_the_predict_time(
        child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(gmc, "PREDICT_TIMEOUT_S", 0.5)
    monkeypatch.setenv("DPC_FAKE_GLINER_SLOW_S", "5")
    assert len(extract("cpu", texts(1))) == 1
    started = time.monotonic()
    assert extract("cpu", texts(1, "MODE__slow")) == []
    assert time.monotonic() - started < 4.0, "the warm child's call got 0.5 s, not the load's time"
    assert any("timed out" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("where", ["log_dir", "python_executable"])
def test_a_child_that_cannot_start_is_said_once_at_warning(child_mode, tmp_path, caplog, where):
    """Finding 3: an OSError from the start (no log folder, no interpreter) was hidden at DEBUG."""
    caplog.set_level(logging.DEBUG, logger=gmc.log.name)
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder", encoding="utf-8")
    if where == "log_dir":
        gmc._child_overrides["log_dir"] = blocker / "logs"
    else:
        gmc._child_overrides["python_executable"] = str(tmp_path / "no-such-python.exe")
    assert extract("cpu", texts(3)) == []
    said = [r for r in caplog.records if "could not start" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.WARNING
    assert "3 of 3" in said[0].getMessage()


def test_an_off_pass_after_the_child_exited_stops_nothing_and_says_nothing(
        child_mode, in_process_gliner, caplog):
    """Finding 4: the kept supervisors made every later off pass log a stop."""
    caplog.set_level(logging.INFO, logger=gmc.log.name)
    pid = pids(extract("cpu", texts(1)))[0]
    assert gmc.has_children()
    gmc._STEADY.stop(stop_kind="idle_unload")
    assert wait_until(lambda: not _pid_exists(pid))
    assert not gmc.has_children(), "a kept supervisor with no process is no child"
    child_mode.state["on"] = False
    extract("cpu", texts(1))
    assert not any("children stop" in r.getMessage() for r in caplog.records)
    assert gmc.stop_children_when_idle("again") is False


def test_an_off_pass_with_the_child_running_says_it_stops_it(child_mode, in_process_gliner, caplog):
    caplog.set_level(logging.INFO, logger=gmc.log.name)
    extract("cpu", texts(1))
    child_mode.state["on"] = False
    extract("cpu", texts(1))
    assert sum("children stop" in r.getMessage() for r in caplog.records) == 1
    assert not gmc.has_children()


@pytest.mark.asyncio
async def test_saving_the_switch_off_with_no_child_running_starts_no_stop(child_mode, host, monkeypatch):
    pid = pids(await asyncio.to_thread(extract, "cpu", texts(1)))[0]
    await asyncio.to_thread(gmc._STEADY.stop, "idle_unload")
    assert wait_until(lambda: not _pid_exists(pid))
    called = []
    monkeypatch.setattr(gmc, "stop_children_when_idle", lambda reason: called.append(reason))
    out = await CoreService.save_background_model_config(host, config={"model_child": False})
    assert out["status"] == "success"
    await asyncio.sleep(0.2)
    assert called == []


@pytest.mark.parametrize("length, sent", [(6000, 5000), (5000, 5000), (120, 120)])
def test_a_text_is_cut_to_the_model_limit_before_the_pipe(child_mode, monkeypatch, length, sent):
    """Finding 5: the whole text crossed the pipe and was cut only in the child."""
    assert kg.GLINER_MAX_TEXT_LEN == 5000
    monkeypatch.setenv("DPC_FAKE_GLINER_NOTE_TEXT", "1")
    item = {"source_id": "long", "text": ("Ada Lovelace " * 1000)[:length]}
    assert len(item["text"]) == length
    assert len(extract("cpu", [item])) == 1
    assert text_lengths(child_mode.loads) == [sent]


class _Broadcasts:
    def __init__(self):
        self.sent = []

    def _schedule_ui_broadcast(self, name, payload, **_kw):
        self.sent.append((name, payload))


@pytest.mark.parametrize("model_name, title, says", [
    ("gliner:cuda", "Entity Extraction Off the Card", "goes on on the CPU"),
    ("gliner:cpu", "Entity Extraction Paused", "is paused for 600s"),
    ("whisper:turbo", "Voice Transcription Paused", "is paused for 600s"),
])
def test_the_pause_notice_names_what_is_paused(model_name, title, says):
    """Finding 6: a paused card child stopped no extraction, yet the notice said it did."""
    host = _Broadcasts()
    CoreService._on_model_child_circuit_open(host, model_name, 3, 600.0, "tail")
    [(name, payload)] = host.sent
    assert name == "notice_toast" and payload["title"] == title
    assert says in payload["message"] and model_name in payload["message"]
