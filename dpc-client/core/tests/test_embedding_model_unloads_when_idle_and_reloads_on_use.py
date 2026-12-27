"""ADR-052 Card 2B: the embedding model unloads after `[memory] idle_unload_s` of
idleness and reloads cleanly on next use.

No real model or GPU is used: `FakeSentenceTransformer` + monkeypatched
`_release_device_memory`. Every test restores module-level state.
"""

from __future__ import annotations

import configparser
import gc
import sys
import threading
import time

import numpy as np
import pytest

from dpc_client_core.dpc_agent import memory
from dpc_client_core.providers import whisper_provider
from dpc_client_core.settings import Settings, _MARK_KEY, _MARK_SECTION, _MARK_VALUE


class FakeSentenceTransformer:
    def __init__(self):
        self.where = "cpu"
        self.moves = []
        self.encoded = []

    def to(self, device=None, dtype=None):
        self.where = device
        self.moves.append((device, dtype))
        return self

    def encode(self, texts, normalize_embeddings=True):
        self.encoded.append(texts)
        if isinstance(texts, str):
            return np.ones(4, dtype=np.float32)
        return np.ones((len(texts), 4), dtype=np.float32)

    def get_sentence_embedding_dimension(self):
        return 4


class NoCache:
    def get(self, *a, **kw):
        return None

    def put(self, *a, **kw):
        pass

    def has(self, *a, **kw):
        return False


@pytest.fixture(autouse=True)
def _no_disk_cache(monkeypatch):
    monkeypatch.setattr(memory, "_get_disk_cache", lambda: NoCache())


@pytest.fixture(autouse=True)
def _restore_memory_module_globals():
    prev_source = memory._embedding_idle_unload_fn
    prev_device = memory._node_embedding_device
    prev_whisper_source = whisper_provider._idle_unload_source
    prev_whisper_cpu = whisper_provider._cpu_route_source
    prev_whisper_listener = whisper_provider._unloaded_listener
    with memory._singleton_lock:
        prev_singletons = dict(memory._singleton_providers)
    try:
        yield
    finally:
        memory.set_embedding_idle_unload_source(prev_source)
        memory.set_node_embedding_device(prev_device)
        whisper_provider.set_idle_unload_source(prev_whisper_source)
        whisper_provider.set_cpu_route_source(prev_whisper_cpu)
        whisper_provider.set_unloaded_listener(prev_whisper_listener)
        with memory._singleton_lock:
            for p in memory._singleton_providers.values():
                if hasattr(p, "_cancel_idle_timer"):
                    p._cancel_idle_timer()
            memory._singleton_providers.clear()
            memory._singleton_providers.update(prev_singletons)


def _read_ini(home):
    parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
    parser.read(home / "config.ini", encoding="utf-8")
    return parser


def _write_old_config(home, memory_section=None):
    lines = ["[hub]", "url = http://localhost:8000", ""]
    if memory_section is not None:
        lines.append("[memory]")
        lines += [f"{k} = {v}" for k, v in memory_section.items()]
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


def _make_provider(monkeypatch, *, device="cpu", idle_unload_s=None):
    freed = []
    loads = []
    monkeypatch.setattr(memory, "_release_device_memory", lambda: freed.append(True))
    # The unload runs a full collection, which takes seconds late in a full run of the suite.
    monkeypatch.setattr(gc, "collect", lambda *a, **kw: 0)
    p = memory.EmbeddingProvider(
        model_name="BAAI/bge-m3", device=device, idle_unload_s=idle_unload_s
    )

    def fake_load():
        if p._model is None:
            p._model = FakeSentenceTransformer()
            loads.append(True)

    monkeypatch.setattr(p, "_load_model", fake_load)
    return p, freed, loads


# --- Settings seeding & getter ---


class TestMemoryIdleUnloadSettings:
    def test_fresh_config_writes_300(self, tmp_path):
        Settings(tmp_path)
        assert _read_ini(tmp_path)["memory"]["idle_unload_s"] == "300"

    def test_old_config_gets_seeded_without_touching_owners_value(self, tmp_path):
        old_home = tmp_path / "old_missing"
        old_home.mkdir()
        _write_old_config(old_home, {"embedding_device": "cpu"})
        s = Settings(old_home)
        assert _read_ini(old_home)["memory"]["idle_unload_s"] == "300"
        assert _read_ini(old_home)["memory"]["embedding_device"] == "cpu"
        assert s.get_embedding_idle_unload_s() == 300.0

        owner_home = tmp_path / "owner_set"
        owner_home.mkdir()
        _write_old_config(owner_home, {"idle_unload_s": "75"})
        s_owner = Settings(owner_home)
        assert _read_ini(owner_home)["memory"]["idle_unload_s"] == "75"
        assert s_owner.get_embedding_idle_unload_s() == 75.0

    def test_zero_and_non_positive_return_zero_meaning_never(self, tmp_path):
        for raw in ("0", "0.0", "-5"):
            sub = tmp_path / f"val_{raw.replace('.', '_')}"
            sub.mkdir()
            _write_old_config(sub, {"idle_unload_s": raw})
            assert Settings(sub).get_embedding_idle_unload_s() == 0.0

    @pytest.mark.parametrize("raw", ["not-a-number", ""])
    def test_invalid_value_falls_back_to_300(self, tmp_path, raw):
        _write_old_config(tmp_path, {"idle_unload_s": raw})
        assert Settings(tmp_path).get_embedding_idle_unload_s() == 300.0


# --- Idle unload & reload ---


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
    monkeypatch.setattr(memory, "threading", _ThreadingWithHeldTimers())
    return HeldTimer.made


def test_idle_timer_unloads_and_calls_model_dropped_then_reloads_on_use(monkeypatch, held_timers):
    p, freed, loads = _make_provider(monkeypatch, device="cuda", idle_unload_s=0.05)
    dropped = []

    class FakeCard:
        def __init__(self):
            self.device_lock = threading.RLock()
            self.in_stint = False
            self.device = "cpu"

        def model_dropped(self):
            dropped.append(True)

        def compute(self, items=1):
            from contextlib import contextmanager

            @contextmanager
            def _ctx():
                with self.device_lock:
                    yield "cpu"

            return _ctx()

    p._card = FakeCard()
    p._gated = True

    vec1 = p.embed("first")
    assert len(vec1) == 4
    assert len(loads) == 1
    assert p._model is not None

    assert held_timers[-1].started and held_timers[-1].delay == 0.05
    held_timers[-1].fire()
    assert p._model is None
    assert dropped == [True]
    assert freed == [True]

    vec2 = p.embed("second")
    assert len(vec2) == 4
    assert len(loads) == 2
    assert p._model is not None
    p.unload()


def test_repeated_embeds_reset_timer_and_keep_model_warm_until_quiet(monkeypatch, held_timers):
    p, _freed, loads = _make_provider(monkeypatch, device="cpu", idle_unload_s=0.12)
    p.embed("call 0")
    assert len(loads) == 1

    for i in range(4):
        before = held_timers[-1]
        p.embed(f"call {i + 1}")
        assert before.cancelled and held_timers[-1] is not before
        before.fire()  # it was already firing when the call cancelled it
        assert p._model is not None
        assert len(loads) == 1  # never reloaded between calls

    assert not held_timers[-1].cancelled
    held_timers[-1].fire()
    assert p._model is None
    p.embed("after quiet")
    assert len(loads) == 2
    p.unload()


def test_zero_or_unwired_source_does_not_auto_unload(monkeypatch):
    p_zero, freed_zero, _ = _make_provider(monkeypatch, device="cpu", idle_unload_s=0.0)
    p_zero.embed("stay")
    assert p_zero._idle_timer is None
    time.sleep(0.08)
    assert p_zero._model is not None and freed_zero == []

    memory.set_embedding_idle_unload_source(None)
    p_unwired, freed_unwired, _ = _make_provider(monkeypatch, device="cpu", idle_unload_s=None)
    p_unwired.embed("stay too")
    assert p_unwired._idle_timer is None
    time.sleep(0.08)
    assert p_unwired._model is not None and freed_unwired == []


def test_card_stint_holds_off_idle_timer_until_stint_exits(monkeypatch):
    p, freed, loads = _make_provider(monkeypatch, device="cpu", idle_unload_s=0.05)
    with p.card_stint("bulk", ["a", "b"]):
        p.embed_batch(["a", "b"])
        assert p._model is not None
        time.sleep(0.12)  # longer than idle_unload_s while stint is still open
        assert p._model is not None, "active card_stint must hold off idle unload"
        assert freed == []

    # Once card_stint exits, the timer arms and unloads the model.
    assert _wait_until(lambda: p._model is None and freed == [True])
    assert freed == [True]
    assert len(loads) == 1


# --- Shutdown cleanup ---


def test_shutdown_unload_embedding_models_handles_empty_and_loaded_and_skips_torch_when_unloaded(monkeypatch):
    # Empty singleton registry does not raise.
    with memory._singleton_lock:
        memory._singleton_providers.clear()
    memory.shutdown_unload_embedding_models()

    # Unloaded provider in registry does not call _release_device_memory / import torch.
    release_calls = []
    monkeypatch.setattr(memory, "_release_device_memory", lambda: release_calls.append(True))
    p_unloaded = memory.EmbeddingProvider(model_name="unloaded-model", device="cpu", idle_unload_s=0.05)
    torch_before = "torch" in sys.modules
    with memory._singleton_lock:
        memory._singleton_providers["unloaded-model"] = p_unloaded
    memory.shutdown_unload_embedding_models()
    assert release_calls == []
    if not torch_before:
        assert "torch" not in sys.modules

    # Loaded provider with armed timer: timer is cancelled and model is dropped.
    p_loaded, freed, _ = _make_provider(monkeypatch, device="cpu", idle_unload_s=60.0)
    p_loaded.embed("warm")
    timer = p_loaded._idle_timer
    assert timer is not None
    with memory._singleton_lock:
        memory._singleton_providers["loaded-model"] = p_loaded
    memory.shutdown_unload_embedding_models()
    assert p_loaded._model is None
    assert p_loaded._idle_timer is None
    assert timer.finished.is_set()
    assert freed == [True]


# --- CoreService wiring ---


def test_core_service_wires_embedding_idle_unload_source_and_unloads_on_shutdown(monkeypatch, tmp_path):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    _write_old_config(tmp_path, {"idle_unload_s": "42"})

    from dpc_client_core import service as service_mod

    svc = service_mod.CoreService(skip_knowledge_index=True)
    assert memory._embedding_idle_unload_fn is not None
    assert memory._embedding_idle_unload_fn() == 42.0

    # Also verify a provider wired only via CoreService picks up 42.0.
    p = memory.EmbeddingProvider(model_name="BAAI/bge-m3", device="cpu")
    assert p._idle_unload_s() == 42.0

    # Verify shutdown_unload_embedding_models is invoked during CoreService.shutdown.
    shutdown_calls = []
    monkeypatch.setattr(memory, "shutdown_unload_embedding_models", lambda: shutdown_calls.append(True))
    # Exercise just the shutdown call path via direct check of shutdown helper + full shutdown if needed:
    import asyncio

    asyncio.run(svc.shutdown())
    assert shutdown_calls == [True]
