"""An extraction that failed is answered with its reason, not with an internal error or nothing.

Choosing the model may fail before there is any reply of a model: the refusal then asked for a
reply that was never set, and the person read "cannot access local variable". And the reason
itself was dropped one layer up for "returned 0 entries", with an empty answer to the caller.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core.knowledge_service import KnowledgeService
from tests.test_extract_knowledge_can_be_cancelled_before_the_vote import CHAT, _llm, _monitor, _node


def _asked(monitor, reply):
    async def ai_query_func(prompt, compute_host=None, model=None, provider=None):
        return {"response": reply}
    monitor.ai_query_func = ai_query_func


@pytest.mark.asyncio
async def test_with_no_model_to_extract_with_the_setting_to_fill_is_named():
    monitor = _monitor(_llm())
    monitor.set_inference_settings(None, None, None)

    proposal = await monitor._generate_commit_proposal(proposed_by="t", initiated_by="t")

    assert proposal.topic == "error"
    assert "cold_fallback_provider" in proposal.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("reply, said", [
    ("I would rather talk about tea.", "did not return valid JSON"),
    ("", "empty response"),
])
async def test_a_reply_that_is_no_json_is_still_told_from_no_reply(reply, said):
    monitor = _monitor(_llm())
    _asked(monitor, reply)

    proposal = await monitor._generate_commit_proposal(proposed_by="t", initiated_by="t")

    assert proposal.topic == "error"
    assert said in proposal.summary


@pytest.mark.asyncio
@pytest.mark.parametrize("topic, summary, reason, said", [
    ("error", "Failed to extract knowledge - set the model", "extraction_failed", "set the model"),
    ("error", "", "no_entries", "0 entries"),
    ("Tea", "Nothing was worth keeping", "no_entries", "0 entries"),
])
async def test_the_caller_and_the_windows_hear_the_same_reason(tmp_path, topic, summary, reason, said):
    llm = _llm()
    monitor = _monitor(llm)

    async def _generate(**kwargs):
        return SimpleNamespace(topic=topic, summary=summary, entries=[], avg_confidence=0.0)
    monitor._generate_commit_proposal = _generate
    svc = _node(tmp_path, monitor, llm)

    result = await KnowledgeService.end_conversation_session(svc, CHAT)

    assert (result["status"], result["reason"]) == ("error", reason)
    assert said in result["message"]
    assert svc.events == [("knowledge_extraction_failed", {
        "conversation_id": CHAT, "reason": reason, "message": result["message"]})]
