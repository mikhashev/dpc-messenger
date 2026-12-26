"""An agent on a peer's model shows the host's rates and cache figure (DPTP v1.25).

The engine measured both and the host kept them: its log and its own usage row had
them, the response did not, so the header of the guest's agent showed the window
alone. Mike, 2026-08-29 and 2026-12-26.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.dpc_agent.loop import round_progress_payload, speed_summary_of
from dpc_client_core.llm_manager import reported_speed
from dpc_client_core.message_handlers.inference_handler import RemoteInferenceResponseHandler
from dpc_client_core.node_ledger import NodeLedger, prompt_cache_split, stated_cached_tokens, stated_speed
from dpc_protocol.protocol import create_remote_inference_response
from tests.test_p2p_coordinator import make_coordinator
from tests.test_the_served_effort_reaches_the_guest_and_both_rows import COUNTED, PEER, _requester

RATES = {"prefill_tok_s": 9800, "decode_tok_s": 62, "total_tok_s": 5900, "elapsed_s": 9.7}


async def _served(tmp_path, **reported):
    """What a host whose engine reported `reported` puts on the wire."""
    coord, svc = make_coordinator()
    svc.firewall.can_request_inference.return_value = True
    svc.llm_manager.providers = {"ollama_local": SimpleNamespace(config={})}
    svc.llm_manager.query = AsyncMock(return_value={
        "response": "pong", "model": "qwen3:8b", "provider": "ollama_local",
        "prompt_tokens": 40, "response_tokens": 1, "tokens_used": 41, **reported,
    })
    coord._ledger = NodeLedger(tmp_path / "host")
    await coord.handle_inference_request("peer-1", "req-1", "ping")
    return svc.p2p_manager.send_message_to_peer.call_args[0][1]["payload"]


async def _received(payload):
    handler = RemoteInferenceResponseHandler(SimpleNamespace(_pending_inference_requests={}))
    future = asyncio.get_running_loop().create_future()
    handler.service._pending_inference_requests[payload["request_id"]] = future
    await handler.handle(PEER, payload)
    return future.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [0, 30, 40])
async def test_the_figures_go_from_the_hosts_engine_to_the_guests_header(tmp_path, cached):
    payload = await _served(tmp_path, speed=RATES, cached_tokens=cached)
    adapter, ledger = _requester(tmp_path, await _received(payload))

    _, usage = await adapter.chat([{"role": "user", "content": "x"}])
    strip = round_progress_payload(
        usage.get("speed"), round_idx=1, prompt_tokens=usage["prompt_tokens"],
        context_window=1000, context_reserve=None,
        cached_tokens=prompt_cache_split(usage)["cached_tokens"],
    )

    assert {name: strip[name] for name in RATES} == RATES
    assert (strip["cached_tokens"], strip["prompt_tokens"]) == (cached, 40)
    assert strip["model"] == "qwen3:8b"
    assert speed_summary_of([strip])["decode_tok_s"] == 62
    (row,) = ledger.rows()
    assert row["cached_tokens"] == cached


@pytest.mark.asyncio
async def test_a_host_that_measured_nothing_sends_neither_field(tmp_path):
    payload = await _served(tmp_path)
    assert "speed" not in payload and "cached_tokens" not in payload

    adapter, ledger = _requester(tmp_path, dict(COUNTED))
    _, usage = await adapter.chat([{"role": "user", "content": "x"}])

    assert "speed" not in usage and "cached_tokens" not in usage
    (row,) = ledger.rows()
    assert row["cached_tokens"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("speed, sent", [
    ({**RATES, "alias": "the host's own name", "draft_acceptance": 0.5, "speed_source": "timings"}, RATES),
    ({"prefill_tok_s": 9800}, None),
])
async def test_the_host_sends_only_the_rates_the_spec_names(tmp_path, speed, sent):
    assert (await _served(tmp_path, speed=speed)).get("speed") == sent


@pytest.mark.asyncio
async def test_what_a_peer_sends_that_is_no_figure_is_dropped_and_the_answer_stays():
    result = await _received({
        "request_id": "r", "status": "success", "response": "ok", "prompt_tokens": 40,
        "speed": {"prefill_tok_s": "fast", "decode_tok_s": 62, "total_tok_s": True, "elapsed_s": -1},
        "cached_tokens": 41,
    })

    assert result["response"] == "ok"
    assert "speed" not in result and "cached_tokens" not in result


@pytest.mark.parametrize("value, kept", [
    (RATES, RATES),
    ({**RATES, "alias": "the host's own name", "draft_acceptance": 0.5}, RATES),
    ({"total_tok_s": 5900}, {"total_tok_s": 5900}),
    ({"prefill_tok_s": 9800, "total_tok_s": 5900}, {"total_tok_s": 5900}),
    ({"prefill_tok_s": float("nan"), "decode_tok_s": float("inf")}, {}),
    ({"prefill_tok_s": 0, "decode_tok_s": 0}, {}),
    (None, {}), ([1], {}), ("fast", {}),
])
def test_only_usable_rates_cross(value, kept):
    assert stated_speed(value) == kept


@pytest.mark.parametrize("cached, prompt, kept", [
    (0, 40, 0), (40, 40, 40), (41, 40, None), (-1, 40, None), (True, 40, None),
    ("8", 40, None), (8, None, None), (0, 0, None), (None, 40, None),
])
def test_a_reused_count_fits_inside_its_prompt(cached, prompt, kept):
    assert stated_cached_tokens(cached, prompt) == kept


def test_the_manager_reads_the_rates_of_the_providers_last_call():
    def provider(usage):
        return SimpleNamespace(get_last_usage=lambda: usage)

    assert reported_speed(provider({"speed": {**RATES, "alias": "mine"}})) == {"speed": RATES}
    assert reported_speed(provider({"prompt_tokens": 3})) == {}
    assert reported_speed(provider(None)) == {}


def test_an_error_carries_neither():
    frame = create_remote_inference_response("r", error="no", speed=RATES, cached_tokens=3)
    assert "speed" not in frame["payload"] and "cached_tokens" not in frame["payload"]
