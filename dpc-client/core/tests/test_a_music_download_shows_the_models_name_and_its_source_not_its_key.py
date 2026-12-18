"""The consent dialog and the download notices name a music download by its model, not by its key.

`DOWNLOAD_NAME` (`audiocpp-yue2-stock-models`) stays the key the status, the remembered decline and the events
carry; the offer and the status add `display_name` ("YuE2 3B (Q8_0) for audio.cpp") and the offer `source`
(`<repo> — <file>, <file>`). Mike's call, team chat 742, 2026-12-18. One source for a package's name: the
audio.cpp engine's `package_name`.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.settings import Settings

STOCK = "audiocpp-yue2-stock-models"


class FakeApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


@pytest.fixture
def host(tmp_path):
    settings = Settings(tmp_path / "home")
    api = FakeApi()
    return SimpleNamespace(settings=settings, api=api,
                           service=ModelDownloadService(llm_manager=None, settings=settings, local_api=api))


class TestTheSets:
    def test_every_music_download_has_a_name_of_its_own_that_is_not_its_key(self):
        shown = {s.DOWNLOAD_NAME: s.display_name_of() for s in mmf.SETS.values()}
        assert all(shown.values())
        assert all(name != key for key, name in shown.items())
        # The two YuE2 3B downloads (yue2.cpp's and audio.cpp's) must not read the same.
        assert len(set(shown.values())) == len(shown)
        assert shown["yue2-models"] == "YuE2 3B (Q8_0) for yue2.cpp"
        assert shown[STOCK] == "YuE2 3B (Q8_0) for audio.cpp"

    @pytest.mark.parametrize("chosen,label", [("bf16", "BF16"), ("q8_0", "Q8_0"), ("q4_0", "Q8_0"), (None, "Q8_0")])
    def test_a_packages_name_carries_the_precision_it_downloads(self, chosen, label):
        # q4_0 is not offered for YuE2: the download takes the default, and so does the name.
        assert mmf.AUDIOCPP_YUE2_STOCK_MODELS.display_name_of({"precision": chosen}) == f"YuE2 3B ({label}) for audio.cpp"

    def test_a_packages_name_is_the_one_the_engine_gives_it(self):
        for models in mmf.AUDIOCPP_PACKAGE_SETS.values():
            assert models.NAME == ac.package_name(models.FAMILY, models.BACKBONE)

    def test_the_source_names_the_repository_and_every_file_of_the_chosen_precision(self):
        q8 = mmf.AUDIOCPP_YUE2_STOCK_MODELS.source_of({"precision": "q8_0"})
        assert q8 == ("audio-cpp/Yue2-3B-GGUF — yue2-3b-q8_0.gguf, yue2-vae-f16.gguf, sidecars/yue2-model-config.json, "
                      "sidecars/yue2-generation-config.json, sidecars/yue2-qwen.tiktoken, sidecars/yue2-vae-config.json")
        bf16 = mmf.AUDIOCPP_YUE2_STOCK_MODELS.source_of({"precision": "bf16"})
        assert "yue2-3b-bf16.gguf" in bf16 and "q8_0" not in bf16

    def test_a_set_from_two_repositories_names_each(self, monkeypatch):
        files = (mmf.PinnedFile("a/one", "r", "x.gguf", "x.gguf", 1, "0" * 64, "x"),
                 mmf.PinnedFile("b/two", "r", "y.gguf", "y.gguf", 1, "0" * 64, "y"),
                 mmf.PinnedFile("a/one", "r", "z.gguf", "z.gguf", 1, "0" * 64, "z"))
        models = mmf.MusicModelSet(engine="t", download_name="t-models", purpose="p", consequence="c",
                                   licence={"key": "mit", "url": "u", "note": "n"}, files=files, models_subdir=("t",))
        assert models.source_of() == "a/one — x.gguf, z.gguf; b/two — y.gguf"
        assert models.display_name_of() is None   # no name given: the key is shown


class TestTheService:
    @pytest.mark.asyncio
    async def test_the_offer_carries_the_name_and_the_source(self, host):
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["model_name"] == STOCK
        assert payload["display_name"] == "YuE2 3B (Q8_0) for audio.cpp"
        assert payload["source"].startswith("audio-cpp/Yue2-3B-GGUF — yue2-3b-q8_0.gguf, yue2-vae-f16.gguf")

    @pytest.mark.asyncio
    async def test_the_offer_follows_the_precision_set_in_music_settings(self, host):
        host.settings.set("music", "audiocpp_yue2_precision", "bf16")
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["display_name"] == "YuE2 3B (BF16) for audio.cpp"
        assert "yue2-3b-bf16.gguf" in payload["source"]
        assert host.service.get_status(STOCK)["display_name"] == "YuE2 3B (BF16) for audio.cpp"

    @pytest.mark.asyncio
    async def test_a_download_that_states_no_name_carries_neither_field(self, host, monkeypatch, tmp_path):
        plain = SimpleNamespace(is_present=lambda: False, size_bytes=lambda: 10, location=lambda: str(tmp_path),
                                download=lambda on_progress=None: None)
        monkeypatch.setitem(mds._OTHER_DOWNLOADS, "plain-download", plain)
        await host.service.maybe_emit_required("plain-download", purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert "display_name" not in payload and "source" not in payload
        assert "display_name" not in host.service.get_status("plain-download")

    @pytest.mark.asyncio
    async def test_the_status_names_the_download_after_a_reconnect_too(self, host):
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        everything = host.service.get_all_status()
        assert everything[STOCK] == {"state": "missing", "display_name": "YuE2 3B (Q8_0) for audio.cpp"}
        # Never asked for this session: the default entry is named as well.
        assert host.service.get_status("acestep-models") == {"state": "missing",
                                                             "display_name": "ACE-Step 1.5 for acestep.cpp"}
        # The key stays the key.
        assert STOCK in everything and "YuE2 3B (Q8_0) for audio.cpp" not in everything
