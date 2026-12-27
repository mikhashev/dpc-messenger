"""ADR-055 S0.2: GLiNER entity model unloads after `[knowledge_graph] gliner_idle_unload_s`
of idleness and reloads cleanly on next use.

No real model or GPU is used: a fake GLiNER module + monkeypatched `_release_device_memory`.
Every test restores module-level globals.
"""

from __future__ import annotations

import configparser
import sys
import threading
import time
import types
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent import knowledge_graph as kg
from dpc_client_core.dpc_agent import memory
from dpc_client_core.settings import Settings, _MARK_KEY, _MARK_SECTION, _MARK_VALUE


class FakeGLiNER:
    def __init__(self):
        self.where = "cpu"
        self.moves = []
        self.predicted = []
        self.pause_on_predict: threading.Event | None = None
        self.predict_entered: threading.Event | None = None

    def to(self, device):
        self.where = device
        self.moves.append(device)
        return self

    def predict_entities(self, text, labels, threshold=0.5):
        self.predicted.append(text)
        if self.predict_entered is not None:
            self.predict_entered.set()
        if self.pause_on_predict is not None:
            self.pause_on_predict.wait(20.0)
        return [{"text": "Ada Lovelace", "label": "person", "score": 0.9}]


@pytest.fixture(autouse=True)
def _restore_gliner_globals():
    prev_source = kg._gliner_idle_unload_fn
    prev_model = kg._GLINER_MODEL
    prev_device = kg._GLINER_DEVICE
    prev_gated = kg._GLINER_GATED
    prev_card = kg._GLINER_CARD
    try:
        yield
    finally:
        kg._cancel_gliner_idle_timer()
        kg.set_gliner_idle_unload_source(prev_source)
        kg._GLINER_MODEL = prev_model
        kg._GLINER_DEVICE = prev_device
        kg._GLINER_GATED = prev_gated
        kg._GLINER_CARD = prev_card
        with kg._GLINER_IDLE_LOCK:
            kg._GLINER_ACTIVE_CALLS = 0
            kg._GLINER_UNLOAD_WHEN_IDLE = False


def _read_ini(home):
    parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
    parser.read(home / "config.ini", encoding="utf-8")
    return parser


def _write_old_config(home, kg_section=None):
    lines = ["[hub]", "url = http://localhost:8000", ""]
    if kg_section is not None:
        lines.append("[knowledge_graph]")
        lines += [f"{k} = {v}" for k, v in kg_section.items()]
        lines.append("")
    lines += [f"[{_MARK_SECTION}]", f"{_MARK_KEY} = {_MARK_VALUE}"]
    (home / "config.ini").write_text("\n".join(lines), encoding="utf-8")


def _wait_until(predicate, timeout_s=20.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def fake_gliner(monkeypatch):
    loads = []
    freed = []
    monkeypatch.setattr(memory, "_release_device_memory", lambda: freed.append(True))

    class GLiNER:
        @staticmethod
        def from_pretrained(name, **_kwargs):
            m = FakeGLiNER()
            loads.append(m)
            return m

    module = types.ModuleType("gliner")
    module.GLiNER = GLiNER
    monkeypatch.setitem(sys.modules, "gliner", module)
    kg._GLINER_MODEL = None
    kg._GLINER_DEVICE = None
    kg._GLINER_GATED = False
    kg._GLINER_CARD = None
    return loads, freed


def _extract(device="cpu", n=1):
    graph = SimpleNamespace(_gliner_device=device)
    items = [{"source_id": f"doc-{i}", "text": f"Ada Lovelace wrote algorithms note {i}."}
             for i in range(n)]
    return kg.KnowledgeGraph.extract_entities_gliner(graph, items)


class TestGlinerIdleUnloadSettings:
    def test_fresh_config_writes_300(self, tmp_path):
        Settings(tmp_path)
        assert _read_ini(tmp_path)["knowledge_graph"]["gliner_idle_unload_s"] == "300"

    def test_old_config_gets_seeded_without_touching_owners_value(self, tmp_path):
        old_home = tmp_path / "old_missing"
        old_home.mkdir()
        _write_old_config(old_home, {"gliner_device": "cpu"})
        s = Settings(old_home)
        assert _read_ini(old_home)["knowledge_graph"]["gliner_idle_unload_s"] == "300"
        assert _read_ini(old_home)["knowledge_graph"]["gliner_device"] == "cpu"
        assert s.get_gliner_idle_unload_s() == 300.0

        owner_home = tmp_path / "owner_set"
        owner_home.mkdir()
        _write_old_config(owner_home, {"gliner_idle_unload_s": "90"})
        s_owner = Settings(owner_home)
        assert _read_ini(owner_home)["knowledge_graph"]["gliner_idle_unload_s"] == "90"
        assert s_owner.get_gliner_idle_unload_s() == 90.0

    def test_zero_and_non_positive_return_zero_meaning_never(self, tmp_path):
        for raw in ("0", "0.0", "-5"):
            sub = tmp_path / f"val_{raw.replace('.', '_')}"
            sub.mkdir()
            _write_old_config(sub, {"gliner_idle_unload_s": raw})
            assert Settings(sub).get_gliner_idle_unload_s() == 0.0

    @pytest.mark.parametrize("raw", ["not-a-number", "", "nan", "inf"])
    def test_invalid_value_falls_back_to_300(self, tmp_path, raw):
        _write_old_config(tmp_path, {"gliner_idle_unload_s": raw})
        assert Settings(tmp_path).get_gliner_idle_unload_s() == 300.0


class HeldTimer:
    """`threading.Timer` that fires when the test says so, not while the machine pauses."""

    made: list = []

    def __init__(self, delay, function, args=()):
        self.delay, self.function, self.args = delay, function, args
        self.daemon = self.started = self.cancelled = False
        HeldTimer.made.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        self.function(*self.args)


class _ThreadingWithHeldTimers:
    Timer = HeldTimer

    def __getattr__(self, name):
        return getattr(threading, name)


@pytest.fixture
def held_timers(monkeypatch):
    monkeypatch.setattr(HeldTimer, "made", [])
    monkeypatch.setattr(kg, "threading", _ThreadingWithHeldTimers())
    return HeldTimer.made


def test_idle_timer_unloads_gliner_and_notifies_card_then_reloads_on_use(fake_gliner, held_timers):
    loads, freed = fake_gliner
    dropped = []

    class FakeCard:
        def __init__(self):
            self.device_lock = threading.RLock()
            self.in_stint = False
            self.device = "cpu"
            self.on_gpu = False

        def model_dropped(self):
            dropped.append(True)

    fake_card = FakeCard()
    kg.set_gliner_idle_unload_source(lambda: 0.05)

    out1 = _extract("cpu", 1)
    assert len(out1) == 1
    assert len(loads) == 1
    assert kg._GLINER_MODEL is not None
    assert len(kg.loaded_gliner_models()) == 1

    # Simulate a gated card client attached to verify model_dropped() is invoked on unload.
    kg._GLINER_CARD = fake_card
    kg.schedule_gliner_idle_unload()

    assert held_timers[-1].started and held_timers[-1].delay == 0.05
    held_timers[-1].fire()
    assert kg._GLINER_MODEL is None and freed == [True]
    assert dropped == [True]
    assert kg.loaded_gliner_models() == []

    # Next extraction reloads cleanly and reuses _GLINER_CARD instead of rebuilding it.
    out2 = _extract("cpu", 1)
    assert len(out2) == 1
    assert len(loads) == 2
    assert kg._GLINER_CARD is fake_card


def test_repeated_extractions_reset_timer_and_keep_gliner_warm(fake_gliner, held_timers):
    loads, _freed = fake_gliner
    kg.set_gliner_idle_unload_source(lambda: 0.5)

    _extract("cpu", 1)
    assert len(loads) == 1

    for _ in range(4):
        before = held_timers[-1]
        _extract("cpu", 1)
        assert before.cancelled and held_timers[-1] is not before
        before.fire()  # it was already firing when the call cancelled it
        assert kg._GLINER_MODEL is not None
        assert len(loads) == 1

    assert not held_timers[-1].cancelled
    held_timers[-1].fire()
    assert kg._GLINER_MODEL is None
    _extract("cpu", 1)
    assert len(loads) == 2


def test_active_extraction_holds_off_idle_unload_until_exit(fake_gliner):
    loads, freed = fake_gliner
    kg.set_gliner_idle_unload_source(lambda: 0.05)

    # First load so we have the instance we can pause during the second call.
    _extract("cpu", 1)
    model = loads[0]
    entered = threading.Event()
    release = threading.Event()
    model.predict_entered = entered
    model.pause_on_predict = release

    worker = threading.Thread(target=lambda: _extract("cpu", 1), daemon=True)
    worker.start()
    assert entered.wait(20.0)

    time.sleep(0.12)  # longer than idle_unload_s while predict_entities is still running
    assert kg._GLINER_MODEL is not None
    assert kg.unload_gliner_if_idle() is False

    release.set()
    worker.join(timeout=20.0)

    assert _wait_until(lambda: kg._GLINER_MODEL is None and freed != [])


def test_zero_or_unwired_source_does_not_auto_unload(fake_gliner):
    _loads, freed = fake_gliner
    kg.set_gliner_idle_unload_source(lambda: 0.0)
    _extract("cpu", 1)
    assert kg._GLINER_IDLE_TIMER is None
    time.sleep(0.08)
    assert kg._GLINER_MODEL is not None and freed == []

    kg.set_gliner_idle_unload_source(None)
    _extract("cpu", 1)
    assert kg._GLINER_IDLE_TIMER is None
    time.sleep(0.08)
    assert kg._GLINER_MODEL is not None and freed == []


def test_shutdown_unload_gliner_model_cancels_timer_and_unloads(fake_gliner):
    _loads, freed = fake_gliner
    kg.set_gliner_idle_unload_source(lambda: 60.0)
    _extract("cpu", 1)
    assert kg._GLINER_MODEL is not None
    assert kg._GLINER_IDLE_TIMER is not None

    kg.shutdown_unload_gliner_model()
    assert kg._GLINER_MODEL is None
    assert kg._GLINER_IDLE_TIMER is None
    assert freed == [True]


def test_shutdown_unload_defers_while_extraction_active_then_unloads(fake_gliner):
    loads, freed = fake_gliner
    _extract("cpu", 1)
    model = loads[0]
    entered = threading.Event()
    release = threading.Event()
    model.predict_entered = entered
    model.pause_on_predict = release

    results = []
    worker = threading.Thread(target=lambda: results.append(_extract("cpu", 1)), daemon=True)
    worker.start()
    assert entered.wait(20.0)

    # Shutdown unload during active extraction defers instead of clearing _GLINER_MODEL mid-call.
    assert kg.unload_gliner_model() is False
    assert kg._GLINER_MODEL is model
    assert kg._GLINER_UNLOAD_WHEN_IDLE is True

    release.set()
    worker.join(timeout=20.0)

    assert len(results) == 1 and len(results[0]) == 1
    assert kg._GLINER_MODEL is None
    assert kg._GLINER_UNLOAD_WHEN_IDLE is False
    assert freed == [True]


def test_gliner_to_gpu_raises_runtime_error_when_unloaded():
    kg._GLINER_MODEL = None
    with pytest.raises(RuntimeError, match="unloaded before GPU move"):
        kg._gliner_to_gpu()
