"""The consent dialog and the download notices name a music download by its model, not by its key.

`DOWNLOAD_NAME` (`audiocpp-yue2-stock-models`) stays the key the status, the remembered decline and the events
carry; the offer and the status add `display_name` ("YuE2 3B (Q8_0) for audio.cpp") and the offer `source`
(the repositories) with `missing_files` (`[{name, size_bytes}]`, what Download fetches) and `file_count`.
Mike's call, team chat 742 and 751 (with Anti's points in 750), 2026-12-18. One source for a package's name: the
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
        # Every registered music download has its own distinct name.
        assert len(set(shown.values())) == len(shown)
        assert shown[mmf.AUDIOCPP_ACE_STEP_MODELS.DOWNLOAD_NAME] == mmf.AUDIOCPP_ACE_STEP_MODELS.display_name_of()
        assert shown[STOCK] == "YuE2 3B (Q8_0) for audio.cpp"

    @pytest.mark.parametrize("chosen,label", [("bf16", "BF16"), ("q8_0", "Q8_0"), ("q4_0", "Q8_0"), (None, "Q8_0")])
    def test_a_packages_name_carries_the_precision_it_downloads(self, chosen, label):
        # q4_0 is not offered for YuE2: the download takes the default, and so does the name.
        assert mmf.AUDIOCPP_YUE2_STOCK_MODELS.display_name_of({"precision": chosen}) == f"YuE2 3B ({label}) for audio.cpp"

    def test_a_packages_name_is_the_one_the_engine_gives_it(self):
        for models in mmf.AUDIOCPP_PACKAGE_SETS.values():
            assert models.NAME == ac.package_name(models.FAMILY, models.BACKBONE)

    def test_the_source_names_the_repository_and_the_missing_files_name_the_chosen_precisions(self, tmp_path):
        stock = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        q8 = {"precision": "q8_0", "models_dir": str(tmp_path)}
        assert stock.source_of(q8) == "audio-cpp/Yue2-3B-GGUF"
        assert stock.file_count(q8) == 6
        assert stock.missing_files(q8) == [
            {"name": "yue2-3b-q8_0.gguf", "size_bytes": 4264195616},
            {"name": "yue2-vae-f16.gguf", "size_bytes": 265218656},
            {"name": "sidecars/yue2-model-config.json", "size_bytes": 959},
            {"name": "sidecars/yue2-generation-config.json", "size_bytes": 466},
            {"name": "sidecars/yue2-qwen.tiktoken", "size_bytes": 2561218},
            {"name": "sidecars/yue2-vae-config.json", "size_bytes": 1378}]
        bf16 = [f["name"] for f in stock.missing_files({"precision": "bf16", "models_dir": str(tmp_path)})]
        assert bf16[0] == "yue2-3b-bf16.gguf" and not any("q8_0" in n for n in bf16)

    def test_a_package_missing_one_file_lists_that_file_only(self, tmp_path):
        stock = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        config = {"precision": "q8_0", "models_dir": str(tmp_path)}
        for f in stock.files(config):
            if f.name != "sidecars/yue2-vae-config.json":
                target = tmp_path / f.target
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(target, "wb") as out:
                    out.truncate(f.size)          # sparse: the size is what presence reads
        assert stock.missing_files(config) == [{"name": "sidecars/yue2-vae-config.json", "size_bytes": 1378}]
        assert stock.file_count(config) == 6

    def test_a_set_from_two_repositories_names_each(self, monkeypatch):
        files = (mmf.PinnedFile("a/one", "r", "x.gguf", "x.gguf", 1, "0" * 64, "x"),
                 mmf.PinnedFile("b/two", "r", "y.gguf", "y.gguf", 1, "0" * 64, "y"),
                 mmf.PinnedFile("a/one", "r", "z.gguf", "z.gguf", 1, "0" * 64, "z"))
        models = mmf.MusicModelSet(engine="t", download_name="t-models", purpose="p", consequence="c",
                                   licence={"key": "mit", "url": "u", "note": "n"}, files=files, models_subdir=("t",))
        assert models.source_of() == "a/one, b/two"
        assert models.display_name_of() is None   # no name given: the key is shown


class TestTheService:
    @pytest.mark.asyncio
    async def test_the_offer_carries_the_name_and_the_source(self, host):
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["model_name"] == STOCK
        assert payload["display_name"] == "YuE2 3B (Q8_0) for audio.cpp"
        assert payload["source"] == "audio-cpp/Yue2-3B-GGUF"
        assert payload["file_count"] == 6 and len(payload["missing_files"]) == 6
        assert payload["missing_files"][0] == {"name": "yue2-3b-q8_0.gguf", "size_bytes": 4264195616}

    @pytest.mark.asyncio
    async def test_the_offer_follows_the_precision_set_in_music_settings(self, host):
        host.settings.set("music", "audiocpp_yue2_precision", "bf16")
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["display_name"] == "YuE2 3B (BF16) for audio.cpp"
        assert payload["missing_files"][0]["name"] == "yue2-3b-bf16.gguf"
        assert host.service.get_status(STOCK)["display_name"] == "YuE2 3B (BF16) for audio.cpp"

    @pytest.mark.asyncio
    async def test_a_download_that_states_no_name_carries_neither_field(self, host, monkeypatch, tmp_path):
        plain = SimpleNamespace(is_present=lambda: False, size_bytes=lambda: 10, location=lambda: str(tmp_path),
                                download=lambda on_progress=None: None)
        monkeypatch.setitem(mds._OTHER_DOWNLOADS, "plain-download", plain)
        await host.service.maybe_emit_required("plain-download", purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert not {"display_name", "source", "missing_files", "file_count"} & set(payload)
        assert "display_name" not in host.service.get_status("plain-download")

    @pytest.mark.asyncio
    async def test_the_status_names_the_download_after_a_reconnect_too(self, host):
        await host.service.maybe_emit_required(STOCK, purpose="p", consequence_if_declined="c")
        everything = host.service.get_all_status()
        entry = everything[STOCK]
        assert (entry["state"], entry["display_name"]) == ("missing", "YuE2 3B (Q8_0) for audio.cpp")
        assert entry["file_count"] == 6 and len(entry["missing_files"]) == 6
        # Never asked for this session: the default entry is named and counted as well.
        sheet = host.service.get_status(mmf.AUDIOCPP_SHEETSAGE2_MODELS.DOWNLOAD_NAME)
        assert (sheet["state"], sheet["display_name"], sheet["file_count"]) == (
            "missing",
            mmf.AUDIOCPP_SHEETSAGE2_MODELS.display_name_of(),
            mmf.AUDIOCPP_SHEETSAGE2_MODELS.file_count(),
        )
        # A download that lists no files gets neither field.
        assert set(host.service.get_status("strata")) <= {"state", "error"}
        # The key stays the key.
        assert STOCK in everything and "YuE2 3B (Q8_0) for audio.cpp" not in everything
