"""Jobs not queued through DPC hold the card; the ComfyUI address is a setting; a batch is one call.

Mike, DPC Project #173 and #182 (2026-12-12), after an agent queued 20+ graphs into ComfyUI's
HTTP API from its own script and a local model could have loaded on top of a full card:

- (A) the coordinator reads the configured local ComfyUI's /queue; while an entry is none of
  DPC's jobs, the coordinator's lease holds one open use labelled "N jobs not queued through
  DPC": busy, never asked to yield, so a local engine is refused (wait 0) or waits; when the
  queue has none left the use closes and the usual idle unload (/free) follows. A DPC job is
  told apart by its prompt id or its `dpc:<job_id>` client id; a remote address, or
  `queue_poll_s` 0, is not watched; ComfyUI not answering holds nothing, an unreadable answer
  keeps what was seen.
- `[comfyui] api_url` is the address every tool uses when a call names none, with its
  DPC_COMFYUI_API_URL override; a bad value reads as the documented default and a save of one
  writes nothing.
- An unreachable ComfyUI is an error to the agent loop (the warning mark).
- (C) comfyui_submit takes a batch: each graph is one DPC job with its own save_prefix, one wake
  for the batch; one bad item queues nothing.
- comfyui_capabilities (which took in comfyui_queue_status) marks DPC's jobs and the others.

Every wait is bounded by `until`'s 5 s or a poll of at least 20 ms slack (CLAUDE.md test rules).
"""

from __future__ import annotations

import asyncio
import configparser
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from dpc_client_core.dpc_agent.loop import is_a_refusal_result
from dpc_client_core.dpc_agent.tools import comfyui as cf
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import comfyui_card as comfyui_card_mod
from dpc_client_core.managers.card_lease import LeaseRefusal
from dpc_client_core.managers.comfyui_card import (
    ComfyUIWakeEvent,
    new_comfyui_job,
    set_comfyui_api_url_source,
    set_comfyui_idle_unload_source,
    set_comfyui_queue_poll_source,
)
from dpc_client_core.settings import Settings, _MARK_KEY, _MARK_SECTION, _MARK_VALUE, _SEEDED_KEYS
from tests._card_lease_helpers import BOUND, music, until
from tests.test_comfyui_card_queue_and_swap import (  # noqa: F401  (autouse fixture)
    SIMPLE_WORKFLOW,
    FakeComfyServer,
    _install_coordinator,
    _isolated_card_env,
    _make_ctx,
    _mark_done_on_prompt,
)

LOCAL = "http://127.0.0.1:8188"
OTHER_PORT = "http://127.0.0.1:8189"
REMOTE = "http://203.0.113.5:8188"  # RFC 5737: never a real host


@pytest.fixture(autouse=True)
def _no_address_sources():
    set_comfyui_api_url_source(None)
    set_comfyui_queue_poll_source(None)
    yield
    set_comfyui_api_url_source(None)
    set_comfyui_queue_poll_source(None)


def _entry(pid: str, client_id: str = "forge-script", label: str = "") -> List[Any]:
    prompt = {"9": {"class_type": "SaveImage", "inputs": {"filename_prefix": label}}} if label else {}
    return [0, pid, prompt, {"client_id": client_id}, []]


def _watching(monkeypatch, server: FakeComfyServer, *, url: str = LOCAL, poll_s: float = 0.02):
    coord, client = _install_coordinator(
        monkeypatch, server, vram_free_fn=lambda while_stopping=False: None
    )
    coord._queue_poll_s_override = poll_s
    coord._api_url_fn = lambda: url
    return coord, client


def _comfy_row() -> Dict[str, Any]:
    rows = [r for r in card_lease.queue_snapshot()["holders"] if r["client"] == "external:comfyui-local"]
    return rows[0] if rows else {}


# -- (A) jobs not queued through DPC hold the card -----------------------------------------------


@pytest.mark.asyncio
async def test_jobs_not_queued_through_dpc_make_comfyui_a_busy_holder_and_a_local_engine_does_not_load(
    monkeypatch: pytest.MonkeyPatch,
):
    server = FakeComfyServer()
    server.queue_running = [_entry("ext-1")]
    server.queue_pending = [_entry("ext-2"), _entry("ext-3")]
    set_comfyui_idle_unload_source(lambda: 0.05)
    coord, client = _watching(monkeypatch, server)
    engine = music()
    try:
        coord.start_outside_watch()
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])
        row = _comfy_row()
        assert row["busy"] is True
        assert row["purpose"] == "3 jobs not queued through DPC"
        view = coord.outside_jobs_view()
        assert (view["count"], view["running"], view["pending"]) == (3, 1, 2)

        # A local engine asking with no wait is refused, naming ComfyUI; nobody asked ComfyUI to go.
        with pytest.raises(LeaseRefusal) as refused:
            await engine.lease.acquire("a take", wait_s=0)
        assert "ComfyUI" in str(refused.value)
        # One that waits stays in the line behind it.
        waiter = asyncio.create_task(engine.lease.acquire("a take", wait_s=BOUND))
        await asyncio.sleep(0.1)
        assert not waiter.done() and not engine.lease.granted
        assert server.free_requests == []
        waiter.cancel()
        with pytest.raises((asyncio.CancelledError, LeaseRefusal)):
            await waiter

        # The count follows the queue, and one job reads in the singular (the neighbouring form).
        server.queue_pending = []
        await until(lambda: _comfy_row().get("purpose") == "1 job not queued through DPC")

        # The queue empties: the hold ends, then the idle unload frees ComfyUI and lets go.
        server.queue_running = []
        await until(lambda: not coord.outside_jobs_view()["holds_the_card"])
        await until(lambda: not coord.card_lease.granted)
        assert len(server.free_requests) == 1
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_a_dpc_job_beside_outside_jobs_runs_and_the_hold_ends_when_only_dpcs_are_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    server = FakeComfyServer()
    server.queue_running = [_entry("ext-1")]
    coord, client = _watching(monkeypatch, server)

    def on_prompt(pid: str, body: Dict[str, Any], srv: FakeComfyServer) -> None:
        # ComfyUI queues DPC's job behind the outside one, with the client id DPC sent.
        srv.queue_pending = [[1, pid, body["prompt"], {"client_id": body["client_id"]}, []]]

    server.on_prompt = on_prompt
    try:
        coord.start_outside_watch()
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])
        job = new_comfyui_job(LOCAL, SIMPLE_WORKFLOW, agent_id="a", conversation_id="c", turn_id="t")
        await coord.enqueue(job)
        # Admitted beside the hold on the granted lease: no deadlock on its own lease.
        await until(lambda: job.prompt_id is not None)
        # The outside job ends; only DPC's is left, so the hold ends and DPC's job keeps the card.
        server.queue_running = []
        await until(lambda: not coord.outside_jobs_view()["holds_the_card"])
        assert coord.outside_jobs_view()["count"] == 0
        assert coord.card_lease.granted
        assert _comfy_row()["purpose"] == f"comfyui job {job.job_id}"
        server.queue_pending = []
        server.history[job.prompt_id] = {
            "status": {"status_str": "success", "completed": True, "messages": []}, "outputs": {},
        }
        await until(lambda: job.state == "done")
    finally:
        await coord.shutdown()
        await client.aclose()


def test_a_queue_entry_is_dpcs_by_its_prompt_id_or_its_client_id_and_anything_else_is_not(
    monkeypatch: pytest.MonkeyPatch,
):
    coord, _client = _watching(monkeypatch, FakeComfyServer())
    job = new_comfyui_job(LOCAL, SIMPLE_WORKFLOW)
    job.requested_prompt_id = "req-1"
    coord._jobs_by_id[job.job_id] = job
    reloaded = new_comfyui_job(LOCAL, SIMPLE_WORKFLOW)
    reloaded.prompt_id = "pid-from-before-restart"
    coord._jobs_by_id[reloaded.job_id] = reloaded
    data = {
        "queue_running": [_entry("req-1", client_id="someone")],               # DPC's prompt id
        "queue_pending": [
            _entry("p-2", client_id=f"dpc:{job.job_id}"),                      # DPC's client id
            _entry("pid-from-before-restart", client_id=""),                    # reloaded job
            _entry("p-4", client_id="dpc:comfy_000000000000"),                 # looks like DPC's, is not
            [5, "p-5", {}, {}, []],                                             # no client id at all
            ["malformed"],                                                      # skipped
        ],
    }
    rows = coord.split_queue(data)
    assert [(r["where"], r["prompt_id"], r["job_id"]) for r in rows] == [
        ("running", "req-1", job.job_id),
        ("pending", "p-2", job.job_id),
        ("pending", "pid-from-before-restart", reloaded.job_id),
        ("pending", "p-4", None),
        ("pending", "p-5", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("url, poll_s", [(REMOTE, 0.02), (LOCAL, 0.0)])
async def test_a_remote_address_or_a_poll_of_zero_is_not_watched(
    monkeypatch: pytest.MonkeyPatch, url: str, poll_s: float
):
    monkeypatch.setattr(comfyui_card_mod, "OUTSIDE_WATCH_IDLE_RECHECK_S", 0.02)
    server = FakeComfyServer()
    server.queue_running = [_entry("ext-1")]
    coord, client = _watching(monkeypatch, server, url=url, poll_s=poll_s)
    try:
        coord.start_outside_watch()
        await asyncio.sleep(0.15)
        assert server.queue_requests == 0
        assert coord.outside_jobs_view()["count"] == 0
        assert not coord.card_lease.granted
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
async def test_comfyui_not_answering_holds_nothing_and_an_unreadable_answer_keeps_what_was_seen(
    monkeypatch: pytest.MonkeyPatch,
):
    server = FakeComfyServer()
    server.queue_running = [_entry("ext-1")]
    coord, client = _watching(monkeypatch, server)
    try:
        seen = await coord.read_outside_jobs(LOCAL)
        assert [j["prompt_id"] for j in seen] == ["ext-1"]
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])

        # An answer that is not a queue: unknown, so the hold stands.
        broken = httpx_response_client(500)
        coord._client_getter = lambda: broken
        assert await coord.read_outside_jobs(LOCAL) is None
        assert coord.outside_jobs_view()["count"] == 1

        # Connection refused: ComfyUI runs nothing, the hold ends.
        coord._client_getter = lambda: client
        server.connect_error_on_queue = True
        assert await coord.read_outside_jobs(LOCAL) == []
        await until(lambda: not coord.outside_jobs_view()["holds_the_card"])
        await broken.aclose()
    finally:
        await coord.shutdown()
        await client.aclose()


def httpx_response_client(status: int):
    import httpx

    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, text="boom")),
        trust_env=False,
    )


@pytest.mark.asyncio
async def test_a_yield_is_refused_while_outside_jobs_are_seen(monkeypatch: pytest.MonkeyPatch):
    server = FakeComfyServer()
    coord, client = _watching(monkeypatch, server)
    try:
        coord._outside_jobs = [{"where": "pending", "prompt_id": "ext-1"}]
        coord._last_api_url = LOCAL
        assert await coord._yield_card("swap") == "refused"
        assert server.free_requests == []
        coord._outside_jobs = []
        assert await coord._yield_card("swap") in ("let_go", "nothing_to_give")
    finally:
        await coord.shutdown()
        await client.aclose()


# -- [comfyui] api_url and queue_poll_s ------------------------------------------------------------


def test_the_address_defaults_are_one_figure_in_the_seed_the_card_and_the_tools():
    assert _SEEDED_KEYS[("comfyui", "api_url")][0] == comfyui_card_mod.DEFAULT_COMFYUI_API_URL
    assert cf.DEFAULT_API_URL == comfyui_card_mod.DEFAULT_COMFYUI_API_URL
    assert float(_SEEDED_KEYS[("comfyui", "queue_poll_s")][0]) == comfyui_card_mod.DEFAULT_QUEUE_POLL_S


def test_the_comfyui_keys_are_written_read_overridden_and_a_bad_value_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DPC_COMFYUI_API_URL", raising=False)
    home = tmp_path / "fresh"
    s = Settings(home)
    assert s.get_comfyui_settings() == {"api_url": LOCAL, "queue_poll_s": 5.0, "idle_unload_s": 300.0,
                                        "install_dir": "", "python": "", "extra_args": ""}

    s.set_comfyui_settings(api_url=OTHER_PORT + "/", queue_poll_s=2.5, idle_unload_s=0)
    parser = configparser.ConfigParser(inline_comment_prefixes=("#",))
    parser.read(home / "config.ini", encoding="utf-8")
    assert parser.get("comfyui", "api_url") == OTHER_PORT
    assert parser.get("comfyui", "queue_poll_s") == "2.5"
    assert parser.get("comfyui", "idle_unload_s") == "0"
    assert Settings(home).get_comfyui_api_url() == OTHER_PORT

    # The environment variable wins while set, and the file's value is back once it is unset.
    monkeypatch.setenv("DPC_COMFYUI_API_URL", "http://localhost:8190")
    assert Settings(home).get_comfyui_api_url() == "http://localhost:8190"
    monkeypatch.delenv("DPC_COMFYUI_API_URL")
    assert Settings(home).get_comfyui_api_url() == OTHER_PORT

    # A bad address is refused and the valid figure beside it is not written either.
    for bad in ("127.0.0.1:8188", "ftp://127.0.0.1:8188", "http://", "", "http://127.0.0.1:port"):
        with pytest.raises(ValueError):
            s.set_comfyui_settings(api_url=bad, queue_poll_s=9)
    with pytest.raises(ValueError):
        s.set_comfyui_settings(queue_poll_s=-1)
    assert Settings(home).get_comfyui_settings()["queue_poll_s"] == 2.5

    # A bad value already in the file reads as the documented default.
    monkeypatch.setenv("DPC_COMFYUI_API_URL", "not an address")
    assert Settings(home).get_comfyui_api_url() == LOCAL


def test_an_existing_config_ini_gets_the_two_new_keys_seeded(tmp_path: Path):
    home = tmp_path / "old"
    home.mkdir()
    (home / "config.ini").write_text(
        f"[comfyui]\nidle_unload_s = 120\n\n[{_MARK_SECTION}]\n{_MARK_KEY} = {_MARK_VALUE}\n",
        encoding="utf-8",
    )
    s = Settings(home)
    text = (home / "config.ini").read_text(encoding="utf-8")
    assert "api_url = http://127.0.0.1:8188" in text and "queue_poll_s = 5" in text
    assert s.get_comfyui_idle_unload_s() == 120.0


# -- the tools -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_address_a_tool_uses_is_the_setting_then_the_argument(tmp_path: Path, monkeypatch):
    import httpx

    loop = asyncio.get_running_loop()
    seen: List[tuple] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((f"{request.url.scheme}://{request.url.host}:{request.url.port}", request.url.path))
        return httpx.Response(200, json={"queue_running": [], "queue_pending": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    ctx = _make_ctx(tmp_path, loop=loop)

    async def bases(**kwargs) -> set:
        seen.clear()
        await asyncio.to_thread(cf.comfyui_capabilities, ctx, **kwargs)
        assert "/queue" in {path for _, path in seen}
        return {base for base, _ in seen}

    try:
        assert await bases() == {"http://127.0.0.1:8188"}                    # no source: the default
        set_comfyui_api_url_source(lambda: OTHER_PORT)
        assert await bases() == {"http://127.0.0.1:8189"}                    # the setting
        assert await bases(api_url="http://localhost:8190") == {"http://localhost:8190"}  # the argument
        set_comfyui_api_url_source(lambda: "")                               # an empty setting
        assert await bases() == {"http://127.0.0.1:8188"}
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, args", [
    ("comfyui_capabilities", ()),
    ("comfyui_check", ("p-1",)),
    ("comfyui_wait", ("p-1", 30)),
    ("comfyui_diagnose", ("p-1",)),
])
async def test_an_unreachable_comfyui_is_an_error_to_the_agent_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, args: tuple
):
    import httpx

    loop = asyncio.get_running_loop()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse), trust_env=False)
    monkeypatch.setattr(cf, "_get_client", lambda: client)
    set_comfyui_api_url_source(lambda: OTHER_PORT)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(getattr(cf, tool), ctx, *args)
        assert out.startswith("⚠️ Error: cannot connect to ComfyUI at http://127.0.0.1:8189"), out
        assert "[comfyui] api_url" in out
        assert is_a_refusal_result(tool, out)
        # The neighbour: an ordinary answer is not one.
        assert not is_a_refusal_result(tool, "Status: pending")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_queue_status_marks_dpcs_jobs_and_the_others_and_says_who_holds_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    server = FakeComfyServer()
    coord, client = _watching(monkeypatch, server)
    job = new_comfyui_job(LOCAL, SIMPLE_WORKFLOW)
    job.prompt_id = "dpc-pid"
    coord._jobs_by_prompt["dpc-pid"] = job
    coord._jobs_by_id[job.job_id] = job
    server.queue_running = [_entry("ext-1", label="S01")]
    server.queue_pending = [_entry("dpc-pid", client_id=f"dpc:{job.job_id}")]
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        await coord.read_outside_jobs(LOCAL)
        await until(lambda: coord.outside_jobs_view()["holds_the_card"])
        out = await asyncio.to_thread(cf.comfyui_capabilities, ctx)
        assert "Queue: running=1, pending=1 (DPC's: 1, not queued through DPC: 1)" in out
        assert "RUNNING  ext-1  S01  [NOT queued through DPC]" in out
        assert f"PENDING  dpc-pid  (unlabeled)  [DPC job {job.job_id}]" in out
        assert "DPC holds the GPU card for them" in out
        assert "never POST to ComfyUI directly" in out

        # The neighbour: only DPC's jobs, and no word about the others.
        server.queue_running = []
        await coord.read_outside_jobs(LOCAL)
        out = await asyncio.to_thread(cf.comfyui_capabilities, ctx)
        assert "Queue: running=0, pending=1 (DPC's: 1, not queued through DPC: 0)" in out
        assert "never POST" not in out
    finally:
        await coord.shutdown()
        await client.aclose()


# -- (C) a batch in one call ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_batch_queues_one_dpc_job_per_graph_with_its_save_prefix_and_wakes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    loop = asyncio.get_running_loop()
    server = FakeComfyServer()
    server.on_prompt = _mark_done_on_prompt()
    wakes: List[ComfyUIWakeEvent] = []

    async def on_wake(ev: ComfyUIWakeEvent) -> bool:
        wakes.append(ev)
        return True

    coord, client = _install_coordinator(
        monkeypatch, server, wake_handler=on_wake, is_local_model_fn=lambda _a, _p: False
    )
    ctx = _make_ctx(tmp_path, loop=loop, turn_id="t-batch")
    ctx._comfyui_managed_turn = True
    folder = Path(ctx.agent_root) / "comfy-ui-workflows"
    folder.mkdir(parents=True)
    (folder / "still_api.json").write_text(json.dumps(SIMPLE_WORKFLOW), encoding="utf-8")
    batch = [
        {"workflow_json": SIMPLE_WORKFLOW, "save_prefix": "S01"},
        {"workflow_json": SIMPLE_WORKFLOW, "save_prefix": "S02"},
        {"workflow": "still_api.json", "save_prefix": "still_03"},
    ]
    try:
        out = await asyncio.to_thread(cf.comfyui_submit, ctx, batch=batch)
        assert out.startswith("Queued a batch of 3 ComfyUI jobs"), out
        assert "never POST to ComfyUI yourself" in out
        job_ids = re.findall(r"job_id=(comfy_[0-9a-f]{12})", out)
        assert len(job_ids) == 3 and len(set(job_ids)) == 3
        jobs = [coord.get_job(j) for j in job_ids]
        await until(lambda: all(j.state == "done" for j in jobs))
        prefixes = [r["body"]["prompt"]["2"]["inputs"]["filename_prefix"] for r in server.prompt_requests]
        assert prefixes == ["S01", "S02", "still_03"]
        assert [r["body"]["client_id"] for r in server.prompt_requests] == [f"dpc:{j}" for j in job_ids]
        assert wakes == []  # the turn is still running: no wake yet
        cf.finish_comfyui_turn(ctx, "t-batch")
        await until(lambda: len(wakes) == 1)
        await asyncio.sleep(0.1)
        assert len(wakes) == 1
        assert sorted(j.job_id for j in wakes[0].jobs) == sorted(job_ids)
    finally:
        await coord.shutdown()
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch, kwargs, words", [
    ([{"workflow_json": SIMPLE_WORKFLOW}, {"workflow": "missing.json"}], {}, "item 2: workflow file not found"),
    ([{"workflow_json": SIMPLE_WORKFLOW}, {"workflow_json": SIMPLE_WORKFLOW, "api_url": LOCAL}], {},
     "unknown field(s) api_url"),
    ([], {}, "non-empty list"),
    ([{"workflow_json": SIMPLE_WORKFLOW}] * 65, {}, "at most 64"),
    ([{"workflow_json": SIMPLE_WORKFLOW}], {"workflow": "x.json"}, "pass either batch or workflow"),
])
async def test_a_bad_batch_queues_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch, kwargs, words
):
    loop = asyncio.get_running_loop()
    server = FakeComfyServer()
    coord, client = _install_coordinator(monkeypatch, server)
    ctx = _make_ctx(tmp_path, loop=loop)
    try:
        out = await asyncio.to_thread(cf.comfyui_submit, ctx, batch=batch, **kwargs)
        assert out.startswith("Error"), out
        assert words in out
        assert coord._jobs_by_id == {}
        assert server.prompt_requests == []
    finally:
        await coord.shutdown()
        await client.aclose()


def test_the_approval_card_of_a_batch_names_every_graph_and_a_foreign_batch_path_goes_through_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from dpc_client_core.dpc_agent import owner_approval

    ctx = _make_ctx(tmp_path)
    verdict = cf._comfyui_submit_approval(ctx, {"batch": [
        {"workflow": "a.json"}, {"workflow_json": SIMPLE_WORKFLOW},
    ]})
    assert isinstance(verdict, owner_approval.Ask)
    assert "a batch of 2 ComfyUI workflows: a.json, a raw workflow" in str(verdict.details)

    checked: List[str] = []
    found = tmp_path / "outside.json"
    found.write_text("{}", encoding="utf-8")

    def gate(_ctx, path, write):
        checked.append(path)
        raise PermissionError(f"{path} is closed to this turn")

    monkeypatch.setattr(cf, "_gated_file", gate)
    refusal = cf._comfyui_foreign_refusal(ctx, {"batch": [{"workflow_json": {}}, {"workflow": str(found)}]})
    assert refusal is not None and refusal.startswith("⚠️ Not run:")
    assert checked == [str(found.resolve())]

    # Only this node's configured server on a foreign request: the setting, not the old constant.
    set_comfyui_api_url_source(lambda: OTHER_PORT)
    assert cf._comfyui_foreign_refusal(ctx, {"api_url": OTHER_PORT}) is None
    refusal = cf._comfyui_foreign_refusal(ctx, {"api_url": LOCAL})
    assert refusal is not None and OTHER_PORT in refusal


def test_the_tool_descriptions_tell_the_agent_to_queue_through_submit():
    tools = {t.name: t.schema for t in cf.get_tools()}
    submit = tools["comfyui_submit"]
    assert "never POST to ComfyUI's HTTP API yourself" in submit["description"]
    assert submit["parameters"]["properties"]["batch"]["maxItems"] == cf.MAX_BATCH_GRAPHS
    assert "not queued through DPC" in tools["comfyui_capabilities"]["description"]
    assert "comfyui_capabilities" in tools["comfyui_progress"]["description"]
    assert "comfyui_queue_status" not in tools
    for schema in tools.values():
        api = schema["parameters"]["properties"].get("api_url")
        if api is not None:
            assert "[comfyui] api_url" in api["description"]


# -- the form's commands ---------------------------------------------------------------------------


class _RecordingApi:
    def __init__(self) -> None:
        self.events: List[Any] = []

    async def broadcast_event(self, name: str, payload: Dict[str, Any]) -> None:
        self.events.append((name, payload))


@pytest.mark.asyncio
async def test_the_comfyui_config_commands_save_from_the_form_and_refuse_a_bad_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from types import SimpleNamespace

    from dpc_client_core.feature_settings_service import FeatureSettingsService
    from dpc_client_core.local_api import ALLOWED_COMMANDS, READ_ONLY_COMMANDS
    from dpc_client_core.service import CoreService

    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    monkeypatch.delenv("DPC_COMFYUI_API_URL", raising=False)
    assert {"get_comfyui_config", "save_comfyui_config"} <= ALLOWED_COMMANDS
    assert "get_comfyui_config" in READ_ONLY_COMMANDS and "save_comfyui_config" not in READ_ONLY_COMMANDS
    api = _RecordingApi()
    host = SimpleNamespace(feature_settings_service=FeatureSettingsService(Settings(tmp_path), api))

    got = await CoreService.get_comfyui_config(host)
    assert got == {"status": "success", "api_url": LOCAL, "queue_poll_s": 5.0, "idle_unload_s": 300.0,
                   "install_dir": "", "python": "", "extra_args": ""}

    out = await CoreService.save_comfyui_config(host, config={"api_url": OTHER_PORT, "queue_poll_s": 0})
    assert out["status"] == "success" and out["api_url"] == OTHER_PORT and out["queue_poll_s"] == 0.0
    assert out["idle_unload_s"] == 300.0  # left out, kept
    assert api.events[-1] == ("comfyui_config_updated",
                              {"api_url": OTHER_PORT, "queue_poll_s": 0.0, "idle_unload_s": 300.0,
                               "install_dir": "", "python": "", "extra_args": ""})

    for bad in ({"api_url": "8189"}, {"queue_poll_s": "often"}, {"port": 8189}):
        refused = await CoreService.save_comfyui_config(host, config=bad)
        assert refused["status"] == "error", bad
    assert (await CoreService.get_comfyui_config(host))["api_url"] == OTHER_PORT
