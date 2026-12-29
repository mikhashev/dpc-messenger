"""A question to an agent or to a model keeps the record it answers.

Messages between people carried `reply_to_message_id`; `execute_ai_query` and `send_image`
dropped it, so the web client showed the reply until it read the history again.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.service import CoreService
from tests import test_an_image_pasted_into_an_agent_chat_is_kept_in_its_history as pasted
from tests import test_audio_and_files_sent_into_an_agent_chat_reach_the_agent as sent
from tests.test_an_ai_chat_prompt_carries_the_current_message_once import _with_a_real_monitor, service  # noqa: F401
from tests.test_multi_attachment_message_round_trip import _make_service_stub, _png_data_url

pytestmark = pytest.mark.asyncio

GIVEN = [("m-1", "m-1"), (None, None), ("", None), ("x" * 129, None), (5, None)]
given = pytest.mark.parametrize("value, kept", GIVEN)


def answers(record):
    return record.get("reply_to_message_id")


@given
@pytest.mark.parametrize("what", ["words", "a file", "a voice", "words for CC"])
async def test_an_agents_chat(tmp_path, signing_identity, monkeypatch, what, value, kept):
    w = sent._world(tmp_path, monkeypatch)
    attachment = {"a file": lambda: {"kind": "file", "file_path": str(sent._picked(w))},
                  "a voice": lambda: sent._voice(sent._recording(w))}.get(what, lambda: None)()
    await CoreService.execute_ai_query(
        w.service, command_id="c", prompt={"words": "look", "words for CC": "@CC look"}.get(what, ""), provider="dpc_agent",
        conversation_id=sent.CID, attachments=[attachment] if attachment else None, reply_to_message_id=value)

    assert [r["status"] for r in w.responses] == ["OK"]
    [question] = sent._users(w)
    assert answers(question) == kept and bool(question.get("attachments")) == bool(attachment)
    assert all(answers(m) is None for m in sent._history(w) if m["role"] != "user")


@given
@pytest.mark.parametrize("many", [False, True], ids=["one picture", "images"])
async def test_pictures_to_an_agent(tmp_path, signing_identity, monkeypatch, many, value, kept):
    temp = tmp_path / "tmp"
    temp.mkdir()
    w = pasted._world(tmp_path, monkeypatch, save=True, temp_dir=temp)
    w.service._prepare_composer_image_item = CoreService._prepare_composer_image_item.__get__(w.service)
    picture = {"images": [{"image_base64": pasted._data_url(), "filename": "a.png"}]} if many else {
        "image_base64": pasted._data_url(), "filename": "a.png"}
    await CoreService.send_image(w.service, pasted.CID, caption="look", chat_provider="dpc_agent",
                                 reply_to_message_id=value, **picture)
    assert answers(pasted._history(w)[0]) == kept


@given
async def test_words_to_a_model(service, value, kept):  # noqa: F811
    monitor = _with_a_real_monitor(service, "local_ai", ["fine"])
    await service.execute_ai_query(command_id="c", prompt="look", include_context=False,
                                   conversation_id="local_ai", reply_to_message_id=value)
    question, answer = monitor.message_history
    assert (answers(question), answers(answer)) == (kept, None)


@given
@pytest.mark.parametrize("many", [False, True], ids=["one picture", "images"])
async def test_pictures_to_a_model(tmp_path, monkeypatch, many, value, kept):
    from dpc_client_core import service as service_mod
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path)
    monitors = {}
    s = _make_service_stub(tmp_path, monitors)
    s.inference_orchestrator.execute_inference = AsyncMock(
        return_value={"response": "fine", "provider": "p", "model": "m"})
    picture = {"images": [{"image_base64": _png_data_url(), "filename": "a.png"}]} if many else {
        "image_base64": _png_data_url(), "filename": "a.png"}
    await s.send_image("local_ai", caption="look", reply_to_message_id=value, **picture)
    question, answer = monitors["local_ai"].message_history
    assert (answers(question), answers(answer)) == (kept, None)


@pytest.mark.parametrize("many", [False, True], ids=["one picture", "images"])
async def test_a_picture_to_a_person_by_the_same_command(tmp_path, monkeypatch, many):
    from dpc_client_core import service as service_mod
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path)
    s = _make_service_stub(tmp_path, {})
    peer = "dpc-node-" + "b" * 32
    s.send_p2p_attachments = AsyncMock()
    s.file_transfer_manager = SimpleNamespace(send_file=AsyncMock(return_value="t"))
    picture = {"images": [{"image_base64": _png_data_url(), "filename": "a.png"}]} if many else {
        "image_base64": _png_data_url(), "filename": "a.png"}
    await s.send_image(peer, reply_to_message_id="m-1", **picture)
    call = s.send_p2p_attachments if many else s.file_transfer_manager.send_file
    assert call.await_args.kwargs["reply_to_message_id"] == "m-1"
