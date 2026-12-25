"""`language` and `task` are arguments of one transcription, never writes onto the
shared Whisper provider: concurrent calls each get their own, a peer's request leaves the
owner's configuration alone, and a call through a replaced provider object forwards them.
audio.cpp transcribes only, so a call for a translation is refused.

The audio.cpp server is a stand-in; no model is loaded.
"""

import asyncio
import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider
from tests._whisper_lease_helpers import gpu_whisper
from tests.test_p2p_coordinator import ProvedConnection


async def _hear(p, *calls):
    try:
        await asyncio.gather(*(p.transcribe(path, **kw) for path, kw in calls))
        return dict(zip(p.ran, p.languages))
    finally:
        await p.shutdown_unload(timeout=2)


@pytest.fixture
def provider(monkeypatch):
    p = gpu_whisper(monkeypatch, device="cpu")
    p.language = "en"
    return p


@pytest.mark.asyncio
async def test_concurrent_calls_each_get_their_own_language_and_the_configured_one_stays(provider):
    heard = await _hear(provider, ("a.wav", {"language": "ru"}), ("b.wav", {"language": "German"}), ("c.wav", {}),
                        ("d.wav", {"language": "auto"}), ("e.wav", {"language": "unknown"}))
    assert heard == {"a.wav": "ru", "b.wav": "de", "c.wav": "en", "d.wav": "auto", "e.wav": "auto"}
    assert provider.language == "en"


@pytest.mark.asyncio
async def test_a_translation_is_refused_for_its_call_only(provider):
    with pytest.raises(RuntimeError, match="translat"):
        await provider.transcribe("a.wav", language="ru", task="translate")
    assert await _hear(provider, ("b.wav", {"task": "transcribe"})) == {"b.wav": "en"}


@pytest.mark.asyncio
async def test_a_call_through_a_replaced_object_forwards_its_language_and_task(provider):
    old = LocalWhisperProvider("turbo", {"type": "local_whisper", "device": "cpu", "language": "de"})
    old.hand_over_to(provider)
    await asyncio.gather(old.transcribe("a.wav", language="fr", task="transcribe"), old.transcribe("b.wav"))
    assert dict(zip(provider.ran, provider.languages)) == {"a.wav": "fr", "b.wav": "en"}
    with pytest.raises(RuntimeError, match="translat"):
        await old.transcribe("a.wav", task="translate")
    await provider.shutdown_unload(timeout=2)


class _FakeWhisper:
    def __init__(self):
        self.config = {"type": "local_whisper"}
        self.language = "en"
        self.task = "translate"
        self.calls = []
        self._frozen = True

    def __setattr__(self, name, value):
        if self.__dict__.get("_frozen") and name in ("language", "task"):
            raise AssertionError(f"the shared provider's {name} was written")
        object.__setattr__(self, name, value)

    async def transcribe(self, path, **kwargs):
        # The card ask (ADR-052 S3a: purpose, wait_s, expected_s) is the doors' test's; here the
        # language and the task.
        self.calls.append({k: v for k, v in kwargs.items() if k in ("language", "task")})
        return {"text": "hello", "language": "ru"}


async def _peer_request(language, task=None):
    provider = _FakeWhisper()
    service = MagicMock()
    service.p2p_manager.peers = {"peer-1": ProvedConnection("peer-1")}
    service.p2p_manager.send_message_to_peer = AsyncMock()
    service.llm_manager.providers = {"w": provider}
    service.firewall.can_request_transcription.return_value = True
    coordinator = P2PCoordinator(service)
    audio = base64.b64encode(b"RIFFxxxx").decode()
    kwargs = {} if task is None else {"task": task}
    await coordinator.handle_transcription_request("peer-1", "req-1", audio, "audio/wav",
                                                   provider="w", language=language, **kwargs)
    return provider


@pytest.mark.asyncio
async def test_a_peer_request_passes_its_values_and_leaves_the_provider_alone():
    provider = await _peer_request("ru", "transcribe")
    assert provider.calls == [{"language": "ru", "task": "transcribe"}]
    assert (provider.language, provider.task) == ("en", "translate")


@pytest.mark.asyncio
async def test_a_peer_asking_for_auto_language_does_not_override_it():
    provider = await _peer_request("auto", "transcribe")
    assert provider.calls == [{"task": "transcribe"}]


@pytest.mark.asyncio
async def test_a_peer_that_sent_no_task_leaves_the_providers_configured_task_in_force():
    provider = await _peer_request("ru")
    assert provider.calls == [{"language": "ru"}]
    assert provider.task == "translate"


@pytest.mark.asyncio
async def test_the_message_handler_passes_none_when_the_payload_has_no_task():
    from dpc_client_core.message_handlers.transcription_handler import RemoteTranscriptionRequestHandler
    service = MagicMock()
    service._handle_transcription_request = AsyncMock()
    handler = RemoteTranscriptionRequestHandler(service)
    await handler.handle("peer-1", {"request_id": "r", "audio_base64": "QQ==", "mime_type": "audio/wav"})
    assert service._handle_transcription_request.call_args[0][-1] is None
