"""An execute_ai_query answer reaches every UI client, so it names the conversation it answers.

With two UI clients connected (the Tauri window and a browser on the dev server), a reply to a
message sent from one was shown in whatever chat was open in the other: the payload did not say
where it belonged, and a client that did not send the command fell back to its open chat
(A-SECOND-UI-CLIENTS-AGENT-REPLY-LANDS-IN-THE-CHAT-OPEN-IN-THE-FIRST). The UI half is in
dpc-client/ui/src/lib/utils/aiQueryResponse.test.ts.
"""

import pytest

from dpc_client_core.service import CoreService, _send_ai_query_response


class _Api:
    def __init__(self):
        self.sent = []

    async def send_response_to_all(self, command_id, command, status, payload):
        self.sent.append((command_id, command, status, payload))


def _service():
    service = CoreService.__new__(CoreService)
    service.local_api = _Api()
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_id", ["local_ai", "group-0123456789ab"])
async def test_a_refused_attachment_answer_names_the_chat_it_was_sent_from(conversation_id):
    service = _service()

    await service.execute_ai_query(
        "cmd-1", "hello", conversation_id=conversation_id, attachment={"kind": "file"},
    )

    [(command_id, command, status, payload)] = service.local_api.sent
    assert (command_id, command, status) == ("cmd-1", "execute_ai_query", "ERROR")
    assert payload["conversation_id"] == conversation_id
    assert "only into an agent chat" in payload["message"]


@pytest.mark.asyncio
async def test_the_helper_adds_the_conversation_without_changing_the_callers_payload():
    api = _Api()
    payload = {"content": "hi", "provider": "x"}

    await _send_ai_query_response(
        api, "agent_guide_1", command_id="c", command="execute_ai_query", status="OK", payload=payload,
    )

    assert api.sent == [
        ("c", "execute_ai_query", "OK", {"content": "hi", "provider": "x", "conversation_id": "agent_guide_1"}),
    ]
    assert payload == {"content": "hi", "provider": "x"}
