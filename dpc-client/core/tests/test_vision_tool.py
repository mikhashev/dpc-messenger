"""
Tests for the agent vision tool (dpc_agent/tools/vision.py).

Cover the vision-provider call, path/type/size gating, prompt selection
(question vs default description), the inline JSON output contract, and
failure paths. The LLM manager is faked — these tests must not load a model.
"""

import asyncio
import base64
import json

import pytest

from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.dpc_agent.tools.vision import (
    _MAX_BATCH_IMAGES,
    _describe_image_approval,
    describe_image,
    get_tools,
)
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import card_held_for
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from dpc_client_core.settings import Settings
from tests._acestep_helpers import free_env
from tests.test_one_local_engine_holds_the_card import _llama, _strata


class FakeLLMManager:
    def __init__(self, text="A blue brain-with-circuits icon.", model="qwen3-vl:8b"):
        self.calls = []
        self.providers = {}
        self._text = text
        self._model = model

    async def query(self, prompt, provider_alias=None, return_metadata=False, images=None, **kwargs):
        self.calls.append({
            "prompt": prompt,
            "provider_alias": provider_alias,
            "images": images,
            "return_metadata": return_metadata,
        })
        if return_metadata:
            return {"response": self._text, "model": self._model}
        return self._text


class FakeService:
    def __init__(self, llm_manager):
        self.llm_manager = llm_manager


@pytest.fixture
def agent_root(tmp_path):
    root = tmp_path / "agent_001"
    root.mkdir()
    return root


@pytest.fixture
def image_file(agent_root):
    path = agent_root / "render.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    return path


def make_ctx(agent_root, llm_manager):
    return ToolContext(agent_root=agent_root, dpc_service=FakeService(llm_manager))


class TestOutputContract:
    @pytest.mark.asyncio
    async def test_returns_description_inline_as_json(self, agent_root, image_file):
        llm = FakeLLMManager(text="A red arrow pointing up.")
        ctx = make_ctx(agent_root, llm)

        raw = await describe_image(ctx, "render.png")
        result = json.loads(raw)

        assert result["description"] == "A red arrow pointing up."
        assert result["model"] == "qwen3-vl:8b"
        assert result["question"] is None
        assert result["image_path"].endswith("render.png")

    @pytest.mark.asyncio
    async def test_image_passed_as_base64_with_mime(self, agent_root, image_file):
        llm = FakeLLMManager()
        ctx = make_ctx(agent_root, llm)

        await describe_image(ctx, "render.png")

        img = llm.calls[0]["images"][0]
        assert img["mime_type"] == "image/png"
        assert base64.b64decode(img["base64"]) == image_file.read_bytes()
        assert llm.calls[0]["return_metadata"] is True


class TestPromptSelection:
    @pytest.mark.asyncio
    async def test_question_is_used_in_prompt(self, agent_root, image_file):
        llm = FakeLLMManager()
        ctx = make_ctx(agent_root, llm)

        result = json.loads(await describe_image(ctx, "render.png", question="Is it symmetric?"))

        assert "Is it symmetric?" in llm.calls[0]["prompt"]
        assert result["question"] == "Is it symmetric?"

    @pytest.mark.asyncio
    async def test_default_prompt_when_no_question(self, agent_root, image_file):
        llm = FakeLLMManager()
        ctx = make_ctx(agent_root, llm)

        await describe_image(ctx, "render.png")

        assert "comprehensive description" in llm.calls[0]["prompt"].lower()


class TestProviderSelection:
    @pytest.mark.asyncio
    async def test_model_forwarded_as_provider_alias(self, agent_root, image_file):
        llm = FakeLLMManager()
        ctx = make_ctx(agent_root, llm)

        await describe_image(ctx, "render.png", model="qwen3-vl:8b")

        assert llm.calls[0]["provider_alias"] == "qwen3-vl:8b"

    @pytest.mark.asyncio
    async def test_default_auto_selects_vision_provider(self, agent_root, image_file):
        llm = FakeLLMManager()
        ctx = make_ctx(agent_root, llm)

        await describe_image(ctx, "render.png")

        assert llm.calls[0]["provider_alias"] is None


class FakeProvider:
    def __init__(self, vision: bool):
        self._vision = vision

    def supports_vision(self) -> bool:
        return self._vision


class FakeAdapter:
    def __init__(self, alias, compute_host=""):
        self._alias = alias
        self._compute_host = compute_host

    def _get_agent_provider_alias(self):
        return self._alias


class FakeAgent:
    def __init__(self, adapter):
        self.llm = adapter


def make_agent_ctx(agent_root, llm_manager, alias, compute_host=""):
    """A tool context as the agent builds it: `_agent` carries the LLM adapter."""
    ctx = make_ctx(agent_root, llm_manager)
    ctx._agent = FakeAgent(FakeAdapter(alias, compute_host))
    return ctx


class TestAgentModelGetsTheImage:
    """Mike's rule, 2026-09-18: the agent's own model sees the image when it can."""

    @pytest.mark.asyncio
    async def test_agent_alias_with_vision_is_used(self, agent_root, image_file):
        llm = FakeLLMManager()
        llm.providers = {"bonsai-2": FakeProvider(True)}
        ctx = make_agent_ctx(agent_root, llm, "bonsai-2")

        await describe_image(ctx, "render.png")

        assert llm.calls[0]["provider_alias"] == "bonsai-2"

    @pytest.mark.asyncio
    async def test_blind_agent_alias_falls_back_to_global(self, agent_root, image_file):
        llm = FakeLLMManager()
        llm.providers = {"text-only": FakeProvider(False)}
        ctx = make_agent_ctx(agent_root, llm, "text-only")

        await describe_image(ctx, "render.png")

        assert llm.calls[0]["provider_alias"] is None

    @pytest.mark.asyncio
    async def test_explicit_model_overrides_the_agent_alias(self, agent_root, image_file):
        llm = FakeLLMManager()
        llm.providers = {"bonsai-2": FakeProvider(True)}
        ctx = make_agent_ctx(agent_root, llm, "bonsai-2")

        await describe_image(ctx, "render.png", model="qwen3-vl:8b")

        assert llm.calls[0]["provider_alias"] == "qwen3-vl:8b"

    @pytest.mark.asyncio
    async def test_remote_agent_falls_back_to_global(self, agent_root, image_file):
        llm = FakeLLMManager()
        llm.providers = {"bonsai-2": FakeProvider(True)}
        ctx = make_agent_ctx(agent_root, llm, "bonsai-2", compute_host="dpc-node-abc")

        await describe_image(ctx, "render.png")

        assert llm.calls[0]["provider_alias"] is None

    @pytest.mark.asyncio
    async def test_unknown_agent_alias_falls_back_to_global(self, agent_root, image_file):
        llm = FakeLLMManager()
        llm.providers = {}
        ctx = make_agent_ctx(agent_root, llm, "gone")

        await describe_image(ctx, "render.png")

        assert llm.calls[0]["provider_alias"] is None


class TestGating:
    @pytest.mark.asyncio
    async def test_missing_file(self, agent_root):
        result = await describe_image(make_ctx(agent_root, FakeLLMManager()), "nope.png")
        assert "File not found" in result

    @pytest.mark.asyncio
    async def test_directory_rejected(self, agent_root):
        (agent_root / "adir").mkdir()
        result = await describe_image(make_ctx(agent_root, FakeLLMManager()), "adir")
        assert "Not a file" in result

    @pytest.mark.asyncio
    async def test_absolute_path_outside_sandbox_denied(self, agent_root, tmp_path):
        outside = tmp_path / "outside.png"
        outside.write_bytes(b"fake")
        result = await describe_image(make_ctx(agent_root, FakeLLMManager()), str(outside))
        assert "Access denied" in result

    @pytest.mark.asyncio
    async def test_unsupported_extension_rejected(self, agent_root):
        (agent_root / "doc.pdf").write_bytes(b"%PDF-fake")
        result = await describe_image(make_ctx(agent_root, FakeLLMManager()), "doc.pdf")
        assert result.startswith("⚠️")
        assert "Unsupported" in result

    @pytest.mark.asyncio
    async def test_oversize_image_rejected(self, agent_root):
        big = agent_root / "big.png"
        big.write_bytes(b"\x89PNG" + b"0" * (21 * 1024 * 1024))
        result = await describe_image(make_ctx(agent_root, FakeLLMManager()), "big.png")
        assert result.startswith("⚠️")
        assert "too large" in result


class TestFailures:
    @pytest.mark.asyncio
    async def test_no_llm_manager(self, agent_root, image_file):
        ctx = ToolContext(agent_root=agent_root, dpc_service=None)
        result = await describe_image(ctx, "render.png")
        assert result.startswith("⚠️")
        assert "Vision unavailable" in result

    @pytest.mark.asyncio
    async def test_vision_query_error_surfaced(self, agent_root, image_file):
        llm = FakeLLMManager()

        async def boom(*a, **k):
            raise RuntimeError("cuda oom")

        llm.query = boom
        result = await describe_image(make_ctx(agent_root, llm), "render.png")
        assert result.startswith("⚠️")
        assert "cuda oom" in result

    @pytest.mark.asyncio
    async def test_empty_description_reported(self, agent_root, image_file):
        llm = FakeLLMManager(text="   ")
        result = await describe_image(make_ctx(agent_root, llm), "render.png")
        assert result.startswith("⚠️")
        assert "no description" in result


class TestRegistration:
    def test_tool_is_opt_in(self):
        entry = get_tools()[0]
        assert entry.name == "describe_image"
        assert entry.default_enabled is False

    def test_schema_exposes_single_and_batch_paths(self):
        schema = get_tools()[0].schema
        assert schema["parameters"]["required"] == []
        assert set(schema["parameters"]["properties"]) == {"image_path", "image_paths", "question", "model"}


class TestBatchDescribeImage:
    @pytest.mark.asyncio
    async def test_batch_describes_multiple_images_in_one_borrow_with_progress(
        self, agent_root, tmp_path, monkeypatch,
    ):
        (agent_root / "a.png").write_bytes(b"\x89PNG\r\n\x1a\nimg-a")
        (agent_root / "b.png").write_bytes(b"\x89PNG\r\n\x1a\nimg-b")
        dpc_home = tmp_path / "dpc-home"
        dpc_home.mkdir()
        monkeypatch.setattr(base_mod, "DPC_HOME", dpc_home)
        monkeypatch.setattr(base_mod, "resolve_binary", lambda config: tmp_path / "llama-server.exe")
        monkeypatch.setattr(base_mod, "_total_vram_mib", lambda: None)
        monkeypatch.setattr(base_mod, "_free_vram_mib", lambda **_: 30000)
        free_env(monkeypatch)
        settings = Settings(tmp_path / "settings")
        settings.set_local_engine_swap(True, 60, 0)
        base_mod.bind_local_engine_settings(settings)
        monkeypatch.setattr(base_mod, "_LAST_SWAP", None)
        monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
        _ACTIVE_SUPERVISORS.clear()

        swaps = []
        real_note = base_mod.LlamaServerSupervisor._note_swap

        def _rec(self, holder, *a, **kw):
            swaps.append((holder.alias, self.alias))
            real_note(self, holder, *a, **kw)

        monkeypatch.setattr(base_mod.LlamaServerSupervisor, "_note_swap", _rec)

        holder = _strata(tmp_path / "strata-vis", "flash")
        vision_sup = _llama("vision_alias")
        vision_sup.EXCLUSIVE_ON_THE_CARD = True
        _ACTIVE_SUPERVISORS["flash"] = holder
        _ACTIVE_SUPERVISORS["vision_alias"] = vision_sup

        class _SupLLMManager(FakeLLMManager):
            async def query(self, prompt, provider_alias=None, return_metadata=False, images=None, **kwargs):
                await vision_sup.ensure_running()
                return await super().query(prompt, provider_alias, return_metadata, images, **kwargs)

        try:
            await holder.ensure_running()
            llm = _SupLLMManager(text="looks clean")
            progress = []
            ctx = ToolContext(agent_root=agent_root, dpc_service=FakeService(llm), emit_progress_fn=progress.append)

            async with card_held_for("flash", "accepted_request", agent_id="a1", conversation_id="c1") as hold:
                raw = await describe_image(ctx, image_paths=["a.png", "b.png"], model="vision_alias")
                payload = json.loads(raw)
                assert len(payload["results"]) == 2
                assert all(r["description"] == "looks clean" for r in payload["results"])
                assert hold.borrows_used == 1
                assert len(llm.calls) == 2
                assert swaps == [("flash", "vision_alias")]
                await asyncio.wait_for(holder.ensure_running(), 5)

            assert swaps == [("flash", "vision_alias"), ("vision_alias", "flash")]
            assert any("(1/2)" in p for p in progress)
            assert any("(2/2)" in p for p in progress)
        finally:
            await holder.stop()
            await vision_sup.stop()
            _ACTIVE_SUPERVISORS.clear()
            base_mod.bind_local_engine_settings(None)

    @pytest.mark.asyncio
    async def test_batch_partial_file_error_preserves_valid_results(self, agent_root, image_file):
        llm = FakeLLMManager(text="ok image")
        ctx = make_ctx(agent_root, llm)

        payload = json.loads(await describe_image(ctx, image_paths=["render.png", "missing.png"]))

        assert len(payload["results"]) == 2
        assert payload["results"][0]["description"] == "ok image"
        assert "File not found" in payload["results"][1]["error"]
        assert len(llm.calls) == 1

    @pytest.mark.asyncio
    async def test_batch_validation_errors(self, agent_root, image_file):
        ctx = make_ctx(agent_root, FakeLLMManager())
        for kw in (
            {},
            {"image_path": "render.png", "image_paths": ["render.png"]},
            {"image_paths": []},
            {"image_paths": "render.png"},
            {"image_paths": ["render.png", "  "]},
            {"image_paths": [f"img_{i}.png" for i in range(_MAX_BATCH_IMAGES + 1)]},
        ):
            out = await describe_image(ctx, **kw)
            assert out.startswith("⚠️ describe_image:"), (kw, out)

    @pytest.mark.asyncio
    async def test_batch_stop_mid_run_skips_remaining(self, agent_root):
        (agent_root / "1.png").write_bytes(b"\x89PNG\r\n\x1a\none")
        (agent_root / "2.png").write_bytes(b"\x89PNG\r\n\x1a\ntwo")
        stop_ev = asyncio.Event()

        class _StoppingLLM(FakeLLMManager):
            async def query(self, *args, **kwargs):
                stop_ev.set()
                return await super().query(*args, **kwargs)

        llm = _StoppingLLM(text="first")
        ctx = ToolContext(agent_root=agent_root, dpc_service=FakeService(llm))
        ctx.turn_stop_event = stop_ev

        payload = json.loads(await describe_image(ctx, image_paths=["1.png", "2.png"]))
        assert payload["stopped"] is True
        assert payload["skipped"] == 1
        assert len(payload["results"]) == 1
        assert len(llm.calls) == 1

    def test_describe_image_approval_handles_batch_and_validation(self, agent_root):
        from dpc_client_core.dpc_agent.owner_approval import Ask, GPU_CARD_COST_LINE, Refuse

        ctx = make_ctx(agent_root, FakeLLMManager())
        ask = _describe_image_approval(ctx, {"image_paths": ["a.png", "b.png"], "question": "compare"})
        assert isinstance(ask, Ask) and ask.cost == GPU_CARD_COST_LINE
        assert "describe 2 images" in ask.details and "compare" in ask.details

        assert isinstance(_describe_image_approval(ctx, {"image_path": "a.png", "image_paths": ["b.png"]}), Refuse)
        assert isinstance(_describe_image_approval(ctx, {"image_paths": []}), Refuse)
