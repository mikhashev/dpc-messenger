"""ADR-055 S4: with `[background_models] model_child` on, the embedding model (bge-m3) runs in a model
child that exits when idle; small work in a CPU child that never sees the card, a stint in a card
child that exits when the stint ends or an owner asks for the card; a query goes ahead of the next
bulk request, so Active Recall still answers within its bound.

Every child here runs `tests/_fake_embedding_child_handler.py` (stdlib only, no model, 16-value
vectors that carry the pid and device that computed them); the real handler is tested in-process
with fake `sentence_transformers` and `torch` modules. No GPU.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import configparser
import logging
import os
import subprocess
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from dpc_client_core.dpc_agent import context as context_mod
from dpc_client_core.dpc_agent import embedding_model_child as emc
from dpc_client_core.dpc_agent import memory as memory_mod
from dpc_client_core.dpc_agent.memory import EmbeddingProvider, _EmbeddingDiskCache
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.background_model_lease import BackgroundModelLease
from dpc_client_core.model_child import embedding_handler
from dpc_client_core.model_child.errors import (
    ChildInvalidRequestError,
    ChildLoadError,
    ChildNotCachedError,
    ChildOomError,
)
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.service import CoreService
from dpc_client_core.settings import _SEEDED_KEYS, Settings

from tests._card_lease_helpers import fast, holding, nothing_left, until, waiting, whisper  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_ROOT = Path(__file__).resolve().parents[1]
HANDLER_SPEC = "tests._fake_embedding_child_handler:handle"
MODEL = "test/fake-embedder"
DIM = 16
HOLDER = f"embedder:{MODEL}"
PASS_BOUND = 60
#: 20 texts x 1.0 s of CPU each = 20 s, above 10 s + the card child's 6 s start: worth the card.
STINT = 20
#: 12 texts = 12 s: worth the card in-process (>= 10 s), not once the card child's start counts.
BELOW_THE_START = 12
DEVICES = {1: "cpu", 2: "cuda", 3: "mps"}


def _pid_exists(pid) -> bool:
    import psutil

    if pid is None:
        return False
    try:
        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def docs(n, marker="", prefix="doc"):
    return [f"{prefix} {i}: Ada Lovelace wrote the first program. {marker}".strip() for i in range(n)]


def pid_of(vec) -> int:
    return int(round(float(vec[1])))


def device_of(vec) -> str:
    return DEVICES[int(round(float(vec[2])))]


def pids(vectors):
    return [pid_of(v) for v in vectors]


def devices(vectors):
    return [device_of(v) for v in vectors]


def log_lines(path: Path, kind: str):
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [line for line in lines if line.startswith(kind + " ")]


def wait_until(condition, bound=10.0):
    deadline = time.monotonic() + bound
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


class _FakeModel:
    """The in-process model, for the paths that must stay as they were."""

    max_seq_length = 8192

    def __init__(self):
        self.encoded = []

    def to(self, device=None, dtype=None):
        return self

    def get_embedding_dimension(self):
        return DIM

    def encode(self, texts, normalize_embeddings=True):
        single = isinstance(texts, str)
        batch = [texts] if single else list(texts)
        self.encoded.append(batch)
        rows = np.full((len(batch), DIM), 0.25, dtype=np.float32)
        return rows[0] if single else rows


class Provider(EmbeddingProvider):
    """The real provider with an in-process load that loads nothing (the switch-off path)."""

    def __init__(self, device="cpu", max_tokens=4096):
        super().__init__(model_name=MODEL, device=device, max_tokens=max_tokens, local_files_only=True)
        self.load_calls = 0

    def _load_model(self):
        if self._model is not None:
            return
        self.load_calls += 1
        self._model = _FakeModel()


def all_children():
    out = []
    for children in list(emc._SETS.values()):
        out += [c for c in (children.card_child, children.steady) if c is not None]
    return out


def steady():
    return emc._SETS[MODEL].steady


def card_child():
    return emc._SETS[MODEL].card_child


@pytest.fixture
def cache(tmp_path, monkeypatch):
    disk = _EmbeddingDiskCache(tmp_path / "cache")
    monkeypatch.setattr(memory_mod, "_disk_cache", disk)
    monkeypatch.setattr(memory_mod, "_get_disk_cache", lambda: disk)
    return disk


@pytest.fixture
def child_mode(monkeypatch, tmp_path, cache):
    """The switch on, the fake handler in every child, module state fresh; children stopped after."""
    state = {"on": True, "idle": 30.0}
    monkeypatch.setattr(emc, "HANDLER", HANDLER_SPEC)
    monkeypatch.setattr(emc, "_child_overrides", {"log_dir": tmp_path / "logs", "stop_grace_s": 0.5})
    monkeypatch.setattr(emc, "_model_child_source", lambda: state["on"])
    monkeypatch.setattr(emc, "_child_idle_source", lambda: state["idle"])
    monkeypatch.setattr(emc, "_circuit_open_listener", None)
    monkeypatch.setattr(emc, "_model_is_cached", lambda _name: True)
    monkeypatch.setattr(emc, "_card_seen", lambda: False)
    monkeypatch.setattr(emc, "_SETS", {})
    monkeypatch.setattr(emc, "_SHUTTING_DOWN", False)
    monkeypatch.setattr(emc, "_CARD_SEEN", None)
    monkeypatch.setitem(memory_mod.KNOWN_EMBEDDING_DIMENSIONS, MODEL, DIM)
    monkeypatch.setattr(memory_mod, "_release_device_memory", lambda: None)
    log_file = tmp_path / "child.txt"
    monkeypatch.setenv("DPC_FAKE_EMBED_LOG", str(log_file))
    for name in ("DPC_FAKE_EMBED_MODE", "DPC_FAKE_EMBED_SLOW_S", "DPC_FAKE_EMBED_LOAD_S",
                 "DPC_FAKE_EMBED_DIM", "DPC_FAKE_EMBED_OOM_ABOVE"):
        monkeypatch.delenv(name, raising=False)
    existing_pp = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", f"{CORE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(CORE_ROOT))
    yield SimpleNamespace(state=state, log=log_file, logs=tmp_path / "logs", cache=cache)
    for child in all_children():
        child.stop(stop_kind="swap", force=True)


# -- isolation, settings, docs ---------------------------------------------------------------


def test_the_embedding_handler_imports_only_stdlib_in_a_fresh_process():
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{CORE_ROOT}{os.pathsep}{existing_pp}" if existing_pp else str(CORE_ROOT)
    code = (
        "import json, sys; "
        "from dpc_client_core.model_child import embedding_handler; "
        "bad = [m for m in ('torch', 'transformers', 'sentence_transformers', 'numpy', "
        "'dpc_client_core.providers', 'dpc_client_core.dpc_agent', "
        "'dpc_client_core.settings', 'dpc_client_core.service') if m in sys.modules]; "
        "print(json.dumps(bad))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                          timeout=30, check=True)
    assert proc.stdout.strip() == "[]"


def test_embedding_idle_s_is_seeded_read_and_documented(tmp_path):
    assert _SEEDED_KEYS[("background_models", "embedding_idle_s")][0] == "30"
    assert "bge-m3" in _SEEDED_KEYS[("background_models", "model_child")][1]
    fresh = Settings(tmp_path / "fresh")
    assert fresh.get_background_models_embedding_idle_s() == 30.0
    parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
    parser.read(tmp_path / "fresh" / "config.ini", encoding="utf-8")
    assert parser["background_models"]["embedding_idle_s"] == "30"

    # A config.ini written before the key gets it; 0 means never; an unreadable value falls back.
    old = tmp_path / "old"
    old.mkdir()
    (old / "config.ini").write_text("[hub]\nurl = http://localhost:8000\n", encoding="utf-8")
    s_old = Settings(old)
    assert s_old.get_background_models_embedding_idle_s() == 30.0
    s_old.set("background_models", "embedding_idle_s", "0")
    assert s_old.get_background_models_embedding_idle_s() == 0.0
    s_old.set("background_models", "embedding_idle_s", "-5")
    assert s_old.get_background_models_embedding_idle_s() == 0.0
    s_old.set("background_models", "embedding_idle_s", "soon")
    assert s_old.get_background_models_embedding_idle_s() == 30.0
    assert s_old.get_background_model_settings()["embedding_idle_s"] == 30.0

    cfg_doc = (REPO_ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
    assert "embedding_idle_s" in cfg_doc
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
async def test_the_form_saves_embedding_idle_s_and_refuses_a_bad_value_with_its_key(host, tmp_path):
    out = await CoreService.save_background_model_config(host, config={"embedding_idle_s": 45})
    assert out["status"] == "success"
    assert Settings(tmp_path / "home").get_background_models_embedding_idle_s() == 45.0
    got = await CoreService.get_background_model_config(host)
    assert got["embedding_idle_s"] == 45.0
    out = await CoreService.save_background_model_config(host, config={"embedding_idle_s": "0"})
    assert out["status"] == "success"
    assert Settings(tmp_path / "home").get("background_models", "embedding_idle_s") == "0"

    before = (tmp_path / "home" / "config.ini").read_bytes()
    for bad in ("", "  ", "abc", -1, True, None, float("inf")):
        out = await CoreService.save_background_model_config(
            host, config={"gliner_idle_s": 12, "embedding_idle_s": bad})
        assert out["status"] == "error" and "embedding_idle_s" in out["message"], bad
        assert (tmp_path / "home" / "config.ini").read_bytes() == before, "the valid neighbour was not written"


def test_the_worth_rule_counts_the_embedding_card_childs_start():
    lease = BackgroundModelLease(
        "test:worth-embed", kind="embedding", engine="embedder", display="t", vram_mib=None,
        to_gpu=lambda: None, to_cpu=lambda: None,
        gpu_s_per_item=memory_mod._EMBEDDER_GPU_S_PER_ITEM, cpu_s_per_item=memory_mod._EMBEDDER_CPU_S_PER_ITEM,
        move_s=emc.CARD_CHILD_EXIT_S, start_s=emc.CARD_CHILD_START_S)
    assert not lease.worth_the_card(15) and lease.worth_the_card(16)
    assert not lease.worth_the_card(BELOW_THE_START) and lease.worth_the_card(STINT)


# -- the real handler, in-process ------------------------------------------------------------


class _FakeST:
    made = []

    def __init__(self, name, **kwargs):
        self.name, self.kwargs = name, kwargs
        self.max_seq_length = 8192
        self.moved = []
        self.seq_seen = []
        _FakeST.made.append(self)

    def to(self, device=None, dtype=None):
        self.moved.append((device, dtype))
        return self

    def get_embedding_dimension(self):
        return 4

    def encode(self, texts, normalize_embeddings=True):
        assert normalize_embeddings is True
        self.seq_seen.append(self.max_seq_length)
        if any("OOM" in t for t in texts):
            raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")
        return np.arange(len(texts) * 4, dtype=np.float64).reshape(len(texts), 4)


def _fake_torch(cuda=False, bf16_cpu=False):
    torch = types.ModuleType("torch")
    torch.float16, torch.bfloat16, torch.float32 = "fp16", "bf16", "fp32"
    torch.cuda = SimpleNamespace(is_available=lambda: cuda, is_bf16_supported=lambda: True,
                                 empty_cache=lambda: None)
    torch.backends = SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False))
    torch.cpu = SimpleNamespace(_is_avx512_bf16_supported=lambda: bf16_cpu)
    torch.ops = SimpleNamespace(mkldnn=SimpleNamespace(_is_mkldnn_bf16_supported=lambda: bf16_cpu))
    torch.mps = SimpleNamespace(empty_cache=lambda: None)
    return torch


@pytest.fixture
def real_handler(monkeypatch):
    monkeypatch.setattr(embedding_handler, "_STATE", embedding_handler._EmbeddingState())
    _FakeST.made = []

    def install(st_class=_FakeST, **torch_kw):
        st = types.ModuleType("sentence_transformers")
        st.SentenceTransformer = st_class
        monkeypatch.setitem(sys.modules, "sentence_transformers", st)
        monkeypatch.setitem(sys.modules, "torch", _fake_torch(**torch_kw))

    return install


def test_the_handler_answers_raw_float32_rows_with_the_window_applied(real_handler):
    real_handler(bf16_cpu=True)
    reply, raw = embedding_handler.handle(
        "embed", {"model_name": "m", "device": "cpu", "max_tokens": 512, "texts": ["a", "b", "c"]}, b"")
    assert reply["count"] == 3 and reply["dim"] == 4 and reply["dtype"] == "float32"
    assert reply["device"] == "cpu" and "load_s" in reply
    assert np.frombuffer(raw, dtype="<f4").reshape(3, 4).tolist() == np.arange(12).reshape(3, 4).tolist()
    model = _FakeST.made[0]
    assert model.kwargs == {"device": "cpu", "local_files_only": True, "model_kwargs": {"dtype": "bf16"}}
    assert model.seq_seen == [512]
    # Neighbour: a window above the model's own is held at the model's, never raised.
    embedding_handler.handle("embed", {"model_name": "m", "device": "cpu", "max_tokens": 99999,
                                       "texts": ["d"]}, b"")
    assert model.seq_seen == [512, 8192]
    with pytest.raises(ChildInvalidRequestError):
        embedding_handler.handle("load", {"model_name": "other", "device": "cpu"}, b"")


def test_the_card_handler_moves_cpu_weights_in_the_card_dtype_and_refuses_without_a_card(real_handler):
    real_handler(cuda=True, bf16_cpu=False)
    reply, _ = embedding_handler.handle("load", {"model_name": "m", "device": "cuda"}, b"")
    assert reply["device"] == "cuda" and reply["dim"] == 4
    model = _FakeST.made[0]
    assert model.kwargs["device"] == "cpu" and "model_kwargs" not in model.kwargs
    assert model.moved == [("cuda", "fp32")], "fp32 on the card when the CPU has no bf16, as in-process"


def test_the_handler_without_a_card_says_no_cuda(real_handler):
    real_handler(cuda=False)
    with pytest.raises(ChildLoadError) as caught:
        embedding_handler.handle("load", {"model_name": "m", "device": "cuda"}, b"")
    assert caught.value.details == {"stage": "load", "no_cuda": True}


def test_the_handler_maps_a_cache_miss_an_oom_and_another_failure(real_handler):
    class Missing(_FakeST):
        def __init__(self, name, **kwargs):
            raise OSError("We couldn't connect and local_files_only=True; cannot find the requested files")

    real_handler(Missing)
    with pytest.raises(ChildNotCachedError) as caught:
        embedding_handler.handle("load", {"model_name": "m", "device": "cpu"}, b"")
    assert caught.value.details["stage"] == "load" and caught.value.model_name == "m"

    class Broken(_FakeST):
        def __init__(self, name, **kwargs):
            raise OSError("permission denied reading pytorch_model.bin")

    real_handler(Broken)
    with pytest.raises(ChildLoadError) as caught:
        embedding_handler.handle("load", {"model_name": "m", "device": "cpu"}, b"")
    assert caught.value.details["stage"] == "load"

    real_handler()
    with pytest.raises(ChildOomError) as caught:
        embedding_handler.handle("embed", {"model_name": "m", "device": "cpu", "max_tokens": 8,
                                           "texts": ["fine", "OOM here"]}, b"")
    assert caught.value.details["stage"] == "encode"


# -- the switch -----------------------------------------------------------------------------


def test_the_switch_off_keeps_the_in_process_path(child_mode, caplog):
    child_mode.state["on"] = False
    provider = Provider()
    vec = provider.embed("an uncached query")
    assert len(vec) == DIM and provider.load_calls == 1
    assert provider.embed_batch(docs(3))[0] == [0.25] * DIM
    assert MODEL not in emc._SETS and log_lines(child_mode.log, "load") == []

    # Neighbour: a switch that cannot be read is off, said at WARNING.
    def broken():
        raise RuntimeError("config.ini is locked")

    emc._model_child_source = broken
    caplog.set_level(logging.WARNING)
    assert len(provider.embed("another query")) == DIM
    assert MODEL not in emc._SETS
    assert any("model_child is unreadable" in r.getMessage() for r in caplog.records)


def test_switching_on_drops_the_in_process_model_and_switching_off_stops_the_child(child_mode):
    child_mode.state["on"] = False
    provider = Provider()
    provider.embed("first query")
    assert provider._model is not None

    child_mode.state["on"] = True
    vec = provider.embed("second query")
    assert device_of(vec) == "cpu" and provider._model is None, "one model: the in-process copy went"
    pid = pid_of(vec)
    assert _pid_exists(pid)

    child_mode.state["on"] = False
    assert provider.embed("third query") == [0.25] * DIM
    assert not steady().is_running and wait_until(lambda: not _pid_exists(pid))


# -- the CPU child --------------------------------------------------------------------------


def test_a_cached_query_starts_no_child(child_mode):
    provider = Provider()
    stored = np.linspace(0, 1, DIM, dtype=np.float32)
    child_mode.cache.put("cached query", MODEL, 4096, stored)
    assert np.allclose(provider.embed("cached query"), stored)
    assert provider.embed_batch(["cached query"]) == [stored.tolist()]
    with provider.card_stint("index update", ["cached query"]) as where:
        assert where == "cpu"
    assert MODEL not in emc._SETS or not emc._SETS[MODEL].running()
    assert log_lines(child_mode.log, "load") == []

    # Neighbour: one hit and one miss send only the miss to the child.
    out = provider.embed_batch(["cached query", "a miss"])
    assert np.allclose(out[0], stored) and device_of(out[1]) == "cpu"
    assert [line.split()[2] for line in log_lines(child_mode.log, "embed")] == ["1"]


@pytest.mark.parametrize("device", ["cuda", "cpu", None])
def test_the_first_call_starts_a_cpu_child_that_never_sees_the_card(child_mode, monkeypatch, device):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    provider = Provider(device=device)
    vec = provider.embed("an uncached query")
    assert device_of(vec) == "cpu" and len(vec) == DIM
    pid = pid_of(vec)
    assert steady().is_running and pid != os.getpid()
    reply, _ = steady().call("ping")
    assert reply["pid"] == pid and reply["cuda_visible_devices"] == "-1"
    assert log_lines(child_mode.log, "load") == [f"load {pid} cpu -1"]
    assert child_mode.cache.get("an uncached query", MODEL, 4096, DIM) is not None, "the miss is cached"
    rows = memory_mod.loaded_embedding_models()
    assert rows == [{"kind": "embedding", "name": MODEL, "model": MODEL, "location": "ram",
                     "device": "cpu", "in_process": False, "ram_mb": None, "vram_mib": None,
                     "pid": steady().pid}]
    assert memory_mod.loaded_embedding_device() == "cpu"


def test_the_cpu_child_exits_after_its_idle_time(child_mode):
    child_mode.state["idle"] = 0.3
    provider = Provider()
    pid = pid_of(provider.embed("query one"))
    assert wait_until(lambda: not steady().is_running, 10)
    assert wait_until(lambda: not _pid_exists(pid), 10)
    assert memory_mod.loaded_embedding_models() == []
    # The next call starts a fresh child.
    assert pid_of(provider.embed("query two")) != pid


def test_idle_zero_keeps_the_child_and_a_changed_idle_holds_from_the_next_call(child_mode):
    child_mode.state["idle"] = 0
    provider = Provider()
    pid = pid_of(provider.embed("query one"))
    time.sleep(0.6)
    assert steady().is_running and steady().call("ping")[0]["pid"] == pid
    child_mode.state["idle"] = 0.3
    assert pid_of(provider.embed("query two")) == pid
    assert wait_until(lambda: not steady().is_running, 10)


# -- a query goes ahead of bulk work ----------------------------------------------------------


def _requests_in_order(path: Path):
    """`(pid, count, first-text prefix)` of every request the children served, in order."""
    out = []
    for line in log_lines(path, "embed"):
        _, pid, count, rest = line.split(" ", 3)
        out.append((int(pid), int(count), rest))
    return out


def test_a_query_issued_during_a_bulk_batch_answers_before_the_rest_of_the_batch(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "0.3")
    provider = Provider()
    bulk_docs = docs(5 * emc.CPU_CHUNK, "MODE__slow")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        bulk = pool.submit(provider.embed_batch, bulk_docs)
        assert wait_until(lambda: len(log_lines(child_mode.log, "embed")) >= 1, 20)
        # Each request takes 1.2 s (four texts at 0.3 s), so the one running now is still running.
        running_now = len(log_lines(child_mode.log, "embed")) - 1
        started = time.monotonic()
        query = provider.embed("the user asks about Ada")
        waited = time.monotonic() - started
        assert not bulk.done(), "the query came back while the batch still runs"
        out = bulk.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    assert len(out) == len(bulk_docs) and device_of(query) == "cpu"
    order = [rest for _, _, rest in _requests_in_order(child_mode.log)]
    at = next(i for i, rest in enumerate(order) if "the user ask" in rest)
    assert at == running_now + 1, f"the query went right after the request running when it came: {order}"
    assert len(order) == 5 + 1 and all(c <= emc.CPU_CHUNK for _, c, _ in _requests_in_order(child_mode.log))
    assert waited < 4 * 0.3 * 2, "well under the rest of the batch"


def test_a_query_beside_two_bulk_passes_still_waits_for_one_request(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "0.3")
    provider = Provider()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        a = pool.submit(provider.embed_batch, docs(4 * emc.CPU_CHUNK, "MODE__slow", prefix="alpha"))
        b = pool.submit(provider.embed_batch, docs(4 * emc.CPU_CHUNK, "MODE__slow", prefix="beta"))
        assert wait_until(lambda: len(log_lines(child_mode.log, "embed")) >= 1, 20)
        time.sleep(0.3)  # one pass's request runs (1.2 s each), the other's waits in the queue
        running_now = len(log_lines(child_mode.log, "embed")) - 1
        provider.embed("the user asks about Ada")
        a.result(timeout=PASS_BOUND)
        b.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    order = [rest for _, _, rest in _requests_in_order(child_mode.log)]
    at = next(i for i, rest in enumerate(order) if "the user ask" in rest)
    assert at == running_now + 1, f"ahead of the other pass's queued request: {order}"


def test_a_turn_waits_for_recall_as_long_as_the_child_may_take_to_answer():
    # A cold child measured 9.5-9.8 s live and the old 10 s bound dropped a turn's hints; the turn
    # now waits as long as the child's own query limit (ADR-055 Amendment 1).
    assert context_mod._RECALL_WAIT_SEC >= emc.QUERY_TIMEOUT_S
    assert context_mod._RECALL_WAIT_SEC > 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize("with_bulk", [False, True])
async def test_active_recall_answers_within_its_bound_on_a_cold_child(child_mode, monkeypatch, with_bulk):
    # Scaled: a 1.5 s load stands for bge-m3's 5.3-5.6 s start; a bulk pass of 48 texts at 0.25 s
    # each (1 s per request of four) would hold a query behind it for 12 s without the priority;
    # the turn must come back well inside that, though the bound itself is now 120 s.
    monkeypatch.setenv("DPC_FAKE_EMBED_LOAD_S", "1.5")
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "0.25")
    assert context_mod._RECALL_WAIT_SEC == 120.0
    ahead_of_the_bulk = 10.0
    provider = Provider()
    agent_root = child_mode.logs.parent / "agent"
    agent_root.mkdir()

    def candidates(root, human_text, context_text, embedding_provider, visible=None):
        q1 = embedding_provider.embed(human_text)
        q2 = embedding_provider.embed(context_text)
        return [({"source_file": "knowledge/ada.md"}, float(q1[0] + q2[0]))]

    monkeypatch.setattr(context_mod, "_recall_candidates", candidates)
    monkeypatch.setattr(context_mod, "_recall_queries", lambda *a, **k: ("who wrote it", "Ada context"))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        bulk = None
        if with_bulk:
            bulk = pool.submit(provider.embed_batch, docs(12 * emc.CPU_CHUNK, "MODE__slow"))
            await until(lambda: emc._SETS.get(MODEL) is not None and steady() is not None
                        and steady().is_running, 20)
        started = time.monotonic()
        got = await context_mod.recall_off_loop(agent_root, {"id": "t1"}, [], {}, provider)
        took = time.monotonic() - started
        assert got, f"Active Recall gave no hints (took {took:.1f} s)"
        assert took < ahead_of_the_bulk
        if bulk is not None:
            assert not bulk.done(), "the turn did not wait for the whole index"
    finally:
        if with_bulk:
            steady().stop(stop_kind="swap", force=True)
        pool.shutdown(wait=True)


# -- a dead child -----------------------------------------------------------------------------


def test_a_dead_cpu_child_is_logged_at_warning_and_started_again(child_mode, caplog):
    caplog.set_level(logging.WARNING)
    provider = Provider()
    first = pid_of(provider.embed("a query before"))
    with pytest.raises(RuntimeError, match="died"):
        provider.embed("a query that kills it MODE__crash")
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("died during a query" in m for m in warnings)
    assert any("died unexpectedly" in m for m in warnings), "the supervisor's line with the log tail"
    assert wait_until(lambda: not _pid_exists(first))
    assert pid_of(provider.embed("a query after")) != first


def test_a_child_dead_in_a_bulk_batch_fails_the_batch_and_the_next_one_starts_it_again(child_mode, caplog):
    caplog.set_level(logging.WARNING)
    provider = Provider()
    batch = docs(3)
    batch[1] += " MODE__crash"
    with pytest.raises(RuntimeError, match="died"):
        provider.embed_batch(batch)
    assert any("died during a bulk batch" in r.getMessage() for r in caplog.records)
    out = provider.embed_batch(docs(3, prefix="next"))
    assert len(out) == 3 and len(set(pids(out))) == 1
    assert child_mode.cache.get(docs(3)[0], MODEL, 4096, DIM) is None, "nothing of the failed request cached"


def test_three_deaths_pause_the_child_and_tell_the_owner(child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    told = []
    monkeypatch.setattr(emc, "_circuit_open_listener", lambda *args: told.append(args))
    emc._child_overrides["max_deaths"] = 2
    provider = Provider()
    for i in range(2):
        with pytest.raises(RuntimeError, match="died"):
            provider.embed(f"crash {i} MODE__crash")
    assert wait_until(lambda: told), "the notice is sent from the reader thread"
    assert [args[:2] for args in told] == [(f"embedding:{MODEL.rsplit('/', 1)[-1]}:cpu", 2)]
    with pytest.raises(RuntimeError, match="paused"):
        provider.embed("a query while paused")
    assert any("paused after repeated deaths" in r.getMessage() for r in caplog.records)


def test_a_cold_query_queued_behind_the_first_load_waits_for_that_load(child_mode, monkeypatch):
    monkeypatch.setattr(emc, "QUERY_TIMEOUT_S", 0.5)
    monkeypatch.setenv("DPC_FAKE_EMBED_LOAD_S", "1.5")
    provider = Provider()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    try:
        first = pool.submit(provider.embed, "first query")
        assert wait_until(lambda: emc._SETS.get(MODEL) is not None and steady() is not None
                          and steady().is_running, 20)
        second = pool.submit(provider.embed, "second query")
        found = [first.result(timeout=PASS_BOUND), second.result(timeout=PASS_BOUND)]
    finally:
        pool.shutdown(wait=True)
    assert len(set(pids(found))) == 1, "no restart"
    assert len(log_lines(child_mode.log, "load")) == 1


def test_once_the_child_answered_a_hung_query_times_out_at_the_query_time(child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(emc, "QUERY_TIMEOUT_S", 0.5)
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "5")
    provider = Provider()
    provider.embed("a warm-up query")
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        provider.embed("a hung query MODE__slow")
    assert time.monotonic() - started < 4.0, "the warm child's query got 0.5 s, not the load's time"
    assert any("timed out" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


@pytest.mark.parametrize("where", ["log_dir", "python_executable"])
def test_a_child_that_cannot_start_is_said_at_warning(child_mode, tmp_path, caplog, where):
    caplog.set_level(logging.WARNING)
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder", encoding="utf-8")
    if where == "log_dir":
        emc._child_overrides["log_dir"] = blocker / "logs"
    else:
        emc._child_overrides["python_executable"] = str(tmp_path / "no-such-python.exe")
    with pytest.raises(RuntimeError, match="could not start"):
        Provider().embed("a query")
    said = [r for r in caplog.records if "could not start" in r.getMessage()]
    assert len(said) == 1 and said[0].levelno == logging.WARNING


# -- the download consent, a failed load, out of memory, a wrong shape ------------------------


def test_a_model_not_on_disk_asks_for_consent_without_starting_a_child(child_mode, monkeypatch):
    monkeypatch.setattr(emc, "_model_is_cached", lambda _name: False)
    provider = Provider()
    with pytest.raises(ModelNotCachedError) as caught:
        provider.embed("a query")
    assert caught.value.model_name == MODEL
    with pytest.raises(ModelNotCachedError):
        provider.embed_batch(docs(2))
    with provider.card_stint("index rebuild", docs(STINT)) as where:
        assert where == "cpu"
    assert MODEL not in emc._SETS or emc._SETS[MODEL].steady is None
    assert log_lines(child_mode.log, "load") == []


def test_a_child_that_finds_the_model_missing_asks_for_consent_and_exits(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", "not_cached")
    with pytest.raises(ModelNotCachedError) as caught:
        Provider().embed("a query")
    assert caught.value.model_name == MODEL
    assert not steady().is_running, "a failed load leaves no child behind"


@pytest.mark.parametrize("mode, raised, words", [
    ("load_failed", RuntimeError, "did not load"),
    ("oom_load", RuntimeError, "ran out of memory loading"),
    ("missing_extra", ImportError, "voice-memory"),
])
def test_a_failed_load_raises_what_the_in_process_path_raises_and_leaves_no_child(
        child_mode, monkeypatch, mode, raised, words):
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", mode)
    with pytest.raises(raised, match=words):
        Provider().embed_batch(docs(2))
    assert not steady().is_running


def test_out_of_memory_halves_a_batch_until_it_fits(child_mode, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("DPC_FAKE_EMBED_OOM_ABOVE", "1")
    provider = Provider()
    batch = docs(emc.CPU_CHUNK)
    out = provider.embed_batch(batch)
    assert [v[0] for v in out] == [float(len(t)) for t in batch], "every text, in order"
    assert len(set(pids(out))) == 1, "an out-of-memory reply is not a death"
    counts = [c for _, c, _ in _requests_in_order(child_mode.log)]
    assert counts == [4, 2, 1, 1, 2, 1, 1]
    assert sum("did not fit in memory" in r.getMessage() for r in caplog.records) == 3


def test_one_text_out_of_memory_is_raised_not_halved(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", "oom_encode")
    with pytest.raises(RuntimeError, match="out of memory") as caught:
        Provider().embed("one long text")
    assert memory_mod._is_out_of_memory(caught.value)


@pytest.mark.parametrize("mode, words", [
    ("wrong_dim", "vectors of 17 values"),
    ("short_count", "answered 0 vectors for 1 texts"),
    ("short_bytes", "bytes for 1 x 16"),
])
def test_a_vector_of_the_wrong_shape_is_an_error_and_is_not_cached(child_mode, monkeypatch, mode, words):
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", mode)
    provider = Provider()
    with pytest.raises(emc.EmbeddingShapeError, match=words):
        provider.embed("a query")
    assert child_mode.cache.get("a query", MODEL, 4096, DIM) is None
    assert child_mode.cache.get("a query", MODEL, 4096, DIM + 1) is None


@pytest.mark.parametrize("words_apart", [" ", " " * 60])
def test_a_text_crosses_the_pipe_whole_and_the_childs_tokenizer_truncates_it(child_mode, words_apart):
    """Review finding 4: a cut at max_tokens x 32 characters dropped text the tokenizer would have read,
    since whitespace runs collapse; the in-process encode truncates by tokens, so the child must too."""
    provider = Provider(max_tokens=8)
    text = words_apart.join(["Ada"] * 200)
    provider.embed(text)
    [line] = log_lines(child_mode.log, "embed")
    assert int(line.rsplit(" ", 1)[1]) == len(text) > 8 * 32


@pytest.mark.parametrize("length, cut", [(998, False), (1200, True)])
def test_only_a_text_past_the_frame_budget_is_cut_and_said_at_warning(child_mode, monkeypatch, caplog,
                                                                       length, cut):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(emc, "MAX_TEXT_JSON_BYTES", 1000)
    text = "a" * length  # its JSON is two quotes longer
    Provider().embed(text)
    [line] = log_lines(child_mode.log, "embed")
    sent = int(line.rsplit(" ", 1)[1])
    said = [r.getMessage() for r in caplog.records if "fit the model child's frame" in r.getMessage()]
    if cut:
        assert sent + 2 <= 1000 and len(said) == 1 and str(length) in said[0]
    else:
        assert sent == length and said == []


def test_a_bulk_request_stays_within_its_json_budget(child_mode, monkeypatch):
    monkeypatch.setattr(emc, "MAX_REQUEST_TEXT_BYTES", 1000)
    provider = Provider()
    batch = [f"{i} " + "x" * 400 for i in range(emc.CPU_CHUNK)]
    out = provider.embed_batch(batch)
    assert len(out) == len(batch)
    assert [c for _, c, _ in _requests_in_order(child_mode.log)] == [2, 2]
    # Neighbour: one text above the budget still goes, alone.
    assert emc._next_request(["y" * 2000, "z"], 0, 4) == 1


@pytest.mark.parametrize("sizes, counts", [
    ([10_000] * 4, [1, 1, 1, 1]),
    ([3_000] * 4, [4]),
    ([20_000, 100], [1, 1]),
])
def test_a_cpu_bulk_request_stops_at_its_byte_cap_as_well_as_its_count(child_mode, sizes, counts):
    """Review finding 2b: four whole documents in one CPU request can run past Active Recall's bound."""
    assert emc.CPU_REQUEST_MAX_BYTES == 16_000
    batch = [f"{i} " + "x" * (n - 2) for i, n in enumerate(sizes)]
    out = Provider().embed_batch(batch)
    assert [v[0] for v in out] == [float(n) for n in sizes]
    assert [c for _, c, _ in _requests_in_order(child_mode.log)] == counts


# -- switch-off and shutdown -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saving_the_switch_off_stops_the_child_and_saving_it_on_keeps_it(child_mode, host):
    provider = Provider()
    pid = pid_of(await asyncio.to_thread(provider.embed, "a query"))
    out = await CoreService.save_background_model_config(host, config={"model_child": True})
    assert out["status"] == "success"
    await asyncio.sleep(0.3)
    assert steady().is_running, "a save that keeps the switch on keeps the child"
    out = await CoreService.save_background_model_config(host, config={"model_child": False})
    assert out["status"] == "success"
    await until(lambda: not steady().is_running, 10)
    assert wait_until(lambda: not _pid_exists(pid))


def test_switching_off_mid_pass_waits_for_the_pass_then_stops_the_child(child_mode, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "0.1")
    provider = Provider()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        running = pool.submit(provider.embed_batch, docs(4 * emc.CPU_CHUNK, "MODE__slow"))
        assert wait_until(lambda: emc._SETS.get(MODEL) is not None and steady() is not None
                          and steady().is_running, 20)
        assert emc.stop_children_when_idle("test: switched off") is False, "deferred, a pass runs"
        out = running.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    assert len(out) == 4 * emc.CPU_CHUNK and len(set(pids(out))) == 1, "no request failed"
    assert wait_until(lambda: not _pid_exists(pids(out)[0]))
    assert emc._SETS[MODEL].stop_when_idle is None


def test_shutdown_stops_the_children(child_mode):
    pid = pid_of(Provider().embed("a query"))
    memory_mod.shutdown_unload_embedding_models()
    assert not steady().is_running and wait_until(lambda: not _pid_exists(pid))
    assert emc._SHUTTING_DOWN is False


def test_an_off_call_after_the_child_exited_stops_nothing_and_says_nothing(child_mode, caplog):
    caplog.set_level(logging.INFO, logger=emc.log.name)
    provider = Provider()
    pid = pid_of(provider.embed("a query"))
    steady().stop(stop_kind="idle_unload")
    assert wait_until(lambda: not _pid_exists(pid))
    assert not emc.has_children()
    child_mode.state["on"] = False
    provider.embed("an off query")
    assert not any("children of" in r.getMessage() and "stop" in r.getMessage() for r in caplog.records)


# -- the card child -------------------------------------------------------------------------


def _bulk(provider, texts, size=4):
    out = []
    with provider.card_stint("index rebuild", texts) as where:
        for i in range(0, len(texts), size):
            out.extend(provider.embed_batch(texts[i:i + size]))
    return where, out


@pytest.mark.asyncio
async def test_a_stint_starts_a_card_child_that_exits_and_releases_the_lease(child_mode, fast, monkeypatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = Provider(device="cuda")
    seen = {}
    real = emc._ModelChildren.on_card

    def spy(self, card, texts, max_tokens, *, query, expected_dim):
        if "pid" not in seen:
            seen["pid"] = self.card_child.pid
            seen["uses"] = [u.what for u in card_lease.lease_named(HOLDER)._uses]
        return real(self, card, texts, max_tokens, query=query, expected_dim=expected_dim)

    monkeypatch.setattr(emc._ModelChildren, "on_card", spy)
    where, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(STINT)), PASS_BOUND)
    lease = card_lease.lease_named(HOLDER)
    await until(lambda: not lease.granted, 10)
    assert where == "cuda" and devices(out) == ["cuda"] * STINT
    card_pid = pids(out)[0]
    assert set(pids(out)) == {card_pid}
    assert seen["uses"] == ["index rebuild"]
    assert not card_child().is_running and not _pid_exists(seen["pid"]), "exit is the proof"
    assert not _pid_exists(card_pid)
    assert steady() is None or not steady().is_running, "the CPU child was never needed"
    assert log_lines(child_mode.log, "load") == [f"load {card_pid} cuda 0"], "the card child sees the card"
    assert holding() == []
    await nothing_left()


@pytest.mark.asyncio
async def test_a_pass_that_does_not_repay_the_card_childs_start_stays_on_the_cpu(child_mode, fast, monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    asked = []
    monkeypatch.setattr(emc._ModelChildren, "card_child_up", lambda self: asked.append(1))
    provider = Provider(device="cuda")
    where, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(BELOW_THE_START)), PASS_BOUND)
    assert where == "cpu" and devices(out) == ["cpu"] * BELOW_THE_START and asked == []
    assert holding() == [] and waiting() == []


@pytest.mark.asyncio
async def test_a_query_during_a_stint_runs_on_the_card_child(child_mode, fast, monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = Provider(device="cuda")
    seen = {}

    def bulk_and_query():
        texts = docs(STINT)
        with provider.card_stint("index rebuild", texts):
            provider.embed_batch(texts[:4])
            seen["query"] = provider.embed("a query inside the stint")
            provider.embed_batch(texts[4:8])

    await asyncio.wait_for(asyncio.to_thread(bulk_and_query), PASS_BOUND)
    assert device_of(seen["query"]) == "cuda"
    assert steady() is None or not steady().is_running
    await until(lambda: not card_lease.lease_named(HOLDER).granted, 10)
    await nothing_left()


@pytest.mark.asyncio
async def test_an_owner_request_mid_stint_stops_the_card_child_at_once(child_mode, fast, monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    loop = asyncio.get_running_loop()
    w = whisper()
    dictation = {}
    real = emc._ModelChildren.on_card

    async def dictate():
        async with w.lease.use("dictation", wait_s=PASS_BOUND):
            dictation["holding"] = holding()
            dictation["card_child_running"] = card_child().is_running

    def spy(self, card, texts, max_tokens, *, query, expected_dim):
        out = real(self, card, texts, max_tokens, query=query, expected_dim=expected_dim)
        if "task" not in dictation:
            dictation["card_pid"] = self.card_child.pid
            # An owner's dictation arrives while the first request is on the card.
            dictation["task"] = asyncio.run_coroutine_threadsafe(dictate(), loop)
            wait_until(lambda: waiting() == ["whisper:turbo"], 5)
        return out

    monkeypatch.setattr(emc._ModelChildren, "on_card", spy)
    provider = Provider(device="cuda")
    _, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(STINT)), PASS_BOUND)
    await asyncio.wait_for(asyncio.wrap_future(dictation["task"]), PASS_BOUND)
    got = devices(out)
    assert len(got) == STINT and got[:4] == ["cuda"] * 4 and set(got[4:]) == {"cpu"}
    assert dictation["holding"] == ["whisper:turbo"]
    assert dictation["card_child_running"] is False, "gone before the owner got the card"
    assert not _pid_exists(dictation["card_pid"])
    await nothing_left()


@pytest.mark.asyncio
async def test_a_card_child_that_dies_releases_the_lease_and_the_pass_ends_on_the_cpu(
        child_mode, fast, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", "crash_on_card")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = Provider(device="cuda")
    _, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(STINT)), PASS_BOUND)
    assert devices(out) == ["cpu"] * STINT, "the request that killed it is asked again on the CPU"
    card = emc._SETS[MODEL].card
    assert card._gpu_s_per_item == memory_mod._EMBEDDER_GPU_S_PER_ITEM, \
        "the dead child's wait and the CPU retry are not a card figure"
    await until(lambda: not card_lease.lease_named(HOLDER).granted, 10)
    assert holding() == []
    assert any("card child failed" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("load_s,bound_s,on_card", [(1.5, 0.5, False), (0.3, 5.0, True)])
async def test_a_card_load_past_its_own_bound_ends_the_stint_and_one_in_time_says_how_long(
        child_mode, fast, monkeypatch, caplog, load_s, bound_s, on_card):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("DPC_FAKE_EMBED_LOAD_S", str(load_s))
    monkeypatch.setattr(emc, "CARD_LOAD_TIMEOUT_S", bound_s)
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = Provider(device="cuda")
    _, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(STINT)), PASS_BOUND)
    await until(lambda: not card_lease.lease_named(HOLDER).granted, 10)
    assert holding() == []
    if on_card:
        assert devices(out)[0] == "cuda"
        assert any("start and load" in r.getMessage() for r in caplog.records)
    else:
        assert devices(out) == ["cpu"] * STINT
        assert not card_child().is_running
        assert any("did not load within" in r.getMessage() for r in caplog.records
                   if r.levelno == logging.WARNING)
    await nothing_left()


@pytest.mark.asyncio
async def test_a_card_child_that_finds_no_card_keeps_the_model_off_the_card(child_mode, fast, monkeypatch):
    monkeypatch.setenv("DPC_FAKE_EMBED_MODE", "no_cuda")
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    provider = Provider(device="cuda")
    _, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, docs(STINT)), PASS_BOUND)
    assert devices(out) == ["cpu"] * STINT
    assert emc._SETS[MODEL].no_card is True and not card_child().is_running
    asked = []
    monkeypatch.setattr(emc._ModelChildren, "card_child_up", lambda self: asked.append(1))
    _, again = await asyncio.wait_for(
        asyncio.to_thread(_bulk, provider, docs(STINT, prefix="again")), PASS_BOUND)
    assert devices(again) == ["cpu"] * STINT and asked == [], "the next pass does not try the card again"
    await nothing_left()


def test_auto_follows_the_card_guess_and_cpu_never_gates(monkeypatch):
    children = emc._ModelChildren(MODEL)
    monkeypatch.setattr(emc, "_card_seen", lambda: True)
    assert children.route("auto") == ("cpu", True)
    assert children.route(None) == ("cpu", True)
    assert children.route("cuda") == ("cpu", True)
    assert children.route("cpu") == ("cpu", False)
    assert children.route("mps") == ("mps", False)
    monkeypatch.setattr(emc, "_card_seen", lambda: False)
    assert children.route(None) == ("auto", False)
    children.no_card = True
    assert children.route("cuda") == ("cpu", False)


def test_the_card_guess_reads_a_hidden_card_without_importing_torch(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    for value in ("-1", ""):
        monkeypatch.setattr(emc, "_CARD_SEEN", None)
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", value)
        assert emc._card_seen() is False and emc._card_seen() is False
    said = [r.getMessage() for r in caplog.records if "auto device" in r.getMessage()]
    assert said == ["Embedding model: auto device stays off the card (CUDA_VISIBLE_DEVICES hides the card)"] * 2


class _Broadcasts:
    def __init__(self):
        self.sent = []

    def _schedule_ui_broadcast(self, name, payload, **_kw):
        self.sent.append((name, payload))


@pytest.mark.parametrize("model_name, title, says", [
    ("embedding:bge-m3:cuda", "Memory Indexing Off the Card", "goes on on the CPU"),
    ("embedding:bge-m3:cpu", "Memory Search Paused", "is paused for 600s"),
    ("gliner:cpu", "Entity Extraction Paused", "is paused for 600s"),
])
def test_the_pause_notice_names_what_is_paused(model_name, title, says):
    host = _Broadcasts()
    CoreService._on_model_child_circuit_open(host, model_name, 3, 600.0, "tail")
    [(name, payload)] = host.sent
    assert name == "notice_toast" and payload["title"] == title
    assert says in payload["message"] and model_name in payload["message"]


def test_the_service_wires_the_embedding_switch_and_idle_sources():
    source = (CORE_ROOT / "dpc_client_core" / "service.py").read_text(encoding="utf-8")
    assert "embedding_model_child.set_model_child_source(self.settings.get_background_models_model_child)" in source
    assert ("embedding_model_child.set_child_idle_source("
            "self.settings.get_background_models_embedding_idle_s)") in source


# -- review of adc298b8: each finding, its input and a neighbouring one -------------------------


def _pid_devices(path: Path):
    """The device each child pid loaded on, from the fake's load lines."""
    return {int(line.split()[1]): line.split()[2] for line in log_lines(path, "load")}


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["owner_asks", "card_child_dies"])
async def test_a_card_part_that_falls_back_goes_to_the_cpu_in_cpu_sized_requests_outside_the_lock(
        child_mode, fast, monkeypatch, how):
    """Finding 1: a card-sized part (16) went to the CPU child as one request under the device lock."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    loop = asyncio.get_running_loop()
    held_on_cpu = []
    real_ewm = emc._ModelChildren.embed_within_memory

    def spy_ewm(self, child, device, texts, max_tokens, *, query, expected_dim):
        if device != "cuda":
            held_on_cpu.append(self.card.device_lock._is_owned())
        return real_ewm(self, child, device, texts, max_tokens, query=query, expected_dim=expected_dim)

    monkeypatch.setattr(emc._ModelChildren, "embed_within_memory", spy_ewm)
    dictation = {}
    if how == "card_child_dies":
        monkeypatch.setenv("DPC_FAKE_EMBED_MODE", "crash_on_card")
    else:
        w = whisper()
        real = emc._ModelChildren.on_card

        async def dictate():
            async with w.lease.use("dictation", wait_s=PASS_BOUND):
                pass

        def spy(self, card, texts, max_tokens, *, query, expected_dim):
            out = real(self, card, texts, max_tokens, query=query, expected_dim=expected_dim)
            if "task" not in dictation:
                dictation["task"] = asyncio.run_coroutine_threadsafe(dictate(), loop)
                wait_until(lambda: waiting() == ["whisper:turbo"], 5)
            return out

        monkeypatch.setattr(emc._ModelChildren, "on_card", spy)
    provider = Provider(device="cuda")
    texts = docs(2 * emc.CARD_CHUNK)
    _, out = await asyncio.wait_for(asyncio.to_thread(_bulk, provider, texts, emc.CARD_CHUNK), PASS_BOUND)
    if "task" in dictation:
        await asyncio.wait_for(asyncio.wrap_future(dictation["task"]), PASS_BOUND)
    assert [v[0] for v in out] == [float(len(t)) for t in texts], "every text, in order"
    on = _pid_devices(child_mode.log)
    cpu_counts = [c for pid, c, _ in _requests_in_order(child_mode.log) if on.get(pid) == "cpu"]
    assert cpu_counts and max(cpu_counts) <= emc.CPU_CHUNK, cpu_counts
    assert held_on_cpu and not any(held_on_cpu), "the CPU work runs outside the card's device lock"
    await until(lambda: not card_lease.lease_named(HOLDER).granted, 10)
    await nothing_left()


def _recall_index(agent_root: Path):
    import json

    from dpc_client_core.dpc_agent.index_meta import read_meta, write_meta
    from dpc_client_core.dpc_agent.retrieval import VectorAddItem, make_backend_for_agent
    from dpc_client_core.dpc_agent.retrieval.base import TextAddItem

    (agent_root / "knowledge").mkdir(parents=True)
    (agent_root / "config.json").write_text(json.dumps({"memory": {"embedding_model": MODEL}}), encoding="utf-8")
    backend = make_backend_for_agent(agent_root, model_name=MODEL, dimensions=DIM)
    meta = {"source_file": "knowledge/ada.md", "source_path": str(agent_root / "knowledge" / "ada.md"),
            "source_layer": "L5", "heading": "Ada", "text": "Ada wrote the first program"}
    backend.vector.add([VectorAddItem(vector=np.full((1, DIM), 0.25, dtype=np.float32), meta=meta)])
    backend.text.add([TextAddItem(text="Ada wrote the first program", meta=meta)])
    backend.save()
    meta_path = agent_root / "state" / "memory_index" / "index_meta.json"
    saved = read_meta(meta_path)
    saved["header"] = {"model_name": MODEL, "dimensions": DIM, "max_tokens": 4096}
    write_meta(meta_path, saved)


def test_active_recalls_two_queries_go_together_ahead_of_bulk_work(child_mode, monkeypatch):
    """Finding 2a: between Q1 and Q2 the query count fell to 0 and a bulk request slipped in."""
    monkeypatch.setenv("DPC_FAKE_EMBED_SLOW_S", "0.3")
    agent_root = child_mode.logs.parent / "agent"
    _recall_index(agent_root)
    real_search = context_mod.search_visible

    def slow_search(*args, **kwargs):
        time.sleep(0.4)  # longer than a bulk pass takes to send its next request
        return real_search(*args, **kwargs)

    monkeypatch.setattr(context_mod, "search_visible", slow_search)
    provider = Provider()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        bulk = pool.submit(provider.embed_batch, docs(6 * emc.CPU_CHUNK, "MODE__slow"))
        assert wait_until(lambda: len(log_lines(child_mode.log, "embed")) >= 1, 20)
        found = context_mod._recall_candidates(agent_root, "who wrote it first", "Ada context", provider)
        bulk.result(timeout=PASS_BOUND)
    finally:
        pool.shutdown(wait=True)
    assert found
    order = [rest for _, _, rest in _requests_in_order(child_mode.log)]
    q1 = next(i for i, rest in enumerate(order) if "who wrote" in rest)
    q2 = next(i for i, rest in enumerate(order) if "Ada context" in rest)
    assert q2 == q1 + 1, f"no bulk request between Q1 and Q2: {order}"


def test_the_query_turn_is_a_no_op_with_the_switch_off(child_mode):
    child_mode.state["on"] = False
    provider = Provider()
    with provider.query_turn():
        assert len(provider.embed("a query")) == DIM
    assert MODEL not in emc._SETS and provider.load_calls == 1


def test_a_document_for_the_index_is_bulk_work_not_a_query(child_mode, monkeypatch, tmp_path):
    """Finding 6: a whole document written by a tool went to the child as a query."""
    from dpc_client_core.dpc_agent import indexing_pipeline

    seen = []
    real = emc._ModelChildren.call_embed

    def spy(self, child, device, texts, max_tokens, *, query, expected_dim):
        seen.append(query)
        return real(self, child, device, texts, max_tokens, query=query, expected_dim=expected_dim)

    monkeypatch.setattr(emc._ModelChildren, "call_embed", spy)
    note = tmp_path / "note.md"
    note.write_text("# Note\nAda Lovelace wrote the first program.", encoding="utf-8")
    added = []
    backend = SimpleNamespace(vector=SimpleNamespace(add=added.extend), text=SimpleNamespace(add=added.extend))
    provider = Provider()
    assert indexing_pipeline.index_single_file(note, provider, backend) == 1
    provider.embed("a chat query")
    assert seen == [False, True]
    assert added[0].vector.shape == (1, DIM) and device_of(added[0].vector[0]) == "cpu"


def test_a_document_for_the_index_stays_in_process_with_the_switch_off(child_mode, tmp_path):
    from dpc_client_core.dpc_agent import indexing_pipeline

    child_mode.state["on"] = False
    note = tmp_path / "note.md"
    note.write_text("# Note\nAda Lovelace wrote the first program.", encoding="utf-8")
    added = []
    backend = SimpleNamespace(vector=SimpleNamespace(add=added.extend), text=SimpleNamespace(add=added.extend))
    provider = Provider()
    assert indexing_pipeline.index_single_file(note, provider, backend) == 1
    assert provider.load_calls == 1 and MODEL not in emc._SETS
    assert added[0].vector.tolist() == [[0.25] * DIM]


@pytest.mark.parametrize("char, per_request", [("x", 4), ("\u4e2d", 1)])
def test_the_cpu_cap_counts_bytes_so_cjk_text_goes_in_smaller_requests(char, per_request):
    """Zcode #186: four Chinese texts of 4000 characters were 12954 tokens and 11 s in one request.
    In UTF-8 bytes a CJK character weighs three, so the same texts go one per request."""
    texts = [char * 4000] * 4
    assert emc._next_request(texts, 0, emc.CPU_CHUNK, emc.CPU_REQUEST_MAX_BYTES) == per_request


def test_a_request_goes_with_the_live_childs_device_not_the_one_asked(child_mode, monkeypatch):
    """Zcode #186 point 2: 'first caller decides' logged that a later device was ignored, but the
    request still carried it, and the child refused. The live child's own device goes now."""
    first = Provider()
    first.embed("one")
    children = emc.children_for(first.model_name)
    live = children.steady_device
    sent = []
    real = children.call_embed

    def spy(child, device, texts, max_tokens, **kw):
        sent.append(device)
        return real(child, device, texts, max_tokens, **kw)

    monkeypatch.setattr(children, "call_embed", spy)
    monkeypatch.setattr(children, "route", lambda device: ("mps" if live != "mps" else "cpu", False))
    out = Provider().embed("two")
    assert out is not None and sent == [live]
