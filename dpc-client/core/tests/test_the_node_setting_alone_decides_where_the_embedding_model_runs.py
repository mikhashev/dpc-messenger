"""One setting decides where the embedding model runs: the node's, or the automatic
choice.

Board entry THE-AGENT-PROFILE-COPIES-OF-EMBEDDING-DEVICE-STILL-DECIDE-WHILE-THE-FORM-
SAYS-AUTO: `[memory] embedding_device` in config.ini is the only source. "auto" is the
automatic choice — cuda, then mps, then cpu — and any other accepted value is used as
is. The per-profile `memory.embedding_device` copies in privacy_rules.json are migrated
into config.ini once at startup and retired; at runtime nothing consults them any more.

`torch.cuda.is_available` is forced True so auto and cpu have different answers on a
CPU-only runner, and the loader is a stand-in: these test where the weights would go,
not a 2 GB download.
"""

import json
import logging
import sys
import types
from pathlib import Path

import pytest

from dpc_client_core import config_file
from dpc_client_core.background_models_service import (
    BackgroundModelsService, migrate_profile_embedding_devices,
)
from dpc_client_core.dpc_agent import memory
from dpc_client_core.dpc_agent.memory_config import MemoryConfig, get_memory_config
from dpc_client_core.dpc_agent.retrieval.factory import _derive_embedding_metadata
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.settings import Settings


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    import torch
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    memory._singleton_providers.clear()
    saved = memory._node_embedding_device
    yield
    memory._singleton_providers.clear()
    memory._node_embedding_device = saved


@pytest.fixture
def fake_loader(monkeypatch):
    """SentenceTransformer replaced by a recorder of the device it was given."""
    made = {}

    class SentenceTransformer:
        def __init__(self, name, **kwargs):
            made["device"] = kwargs.get("device")
            self.max_seq_length = 8192

        def get_embedding_dimension(self):
            return 1024

    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = SentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    return made


def _provider_of(model_name):
    """The singleton the consumer path built, so a test can ask where it runs."""
    return memory._singleton_providers[model_name]


class TestTheNodeSettingAloneDecides:
    """Through the reader path that used to carry the profile's copy (factory and
    the agent pass no device now); the provider's resolver applies the node setting."""

    def test_a_profile_copy_asking_for_cpu_while_the_node_says_auto_is_not_obeyed(self, fake_loader):
        agent_config = {"memory": {"embedding_model": "test/only-node-a",
                                   "embedding_device": "cpu"}}
        _derive_embedding_metadata(agent_config)
        provider = _provider_of("test/only-node-a")
        assert provider.device == "cuda", \
            "the profile's copy must not decide; auto means the automatic choice"

    def test_the_node_setting_decides_over_a_profile_copy(self, fake_loader):
        memory.set_node_embedding_device("cpu")
        agent_config = {"memory": {"embedding_model": "test/only-node-b",
                                   "embedding_device": "cuda"}}
        _derive_embedding_metadata(agent_config)
        assert _provider_of("test/only-node-b").device == "cpu"

    def test_auto_with_no_node_value_is_the_automatic_choice(self, fake_loader):
        _derive_embedding_metadata({"memory": {"embedding_model": "test/only-node-c"}})
        assert _provider_of("test/only-node-c").device == "cuda"

    def test_the_profile_config_no_longer_carries_a_device(self):
        """The field is gone, not default-None: a hand-written copy is dropped by
        from_dict and changes nothing."""
        assert "embedding_device" not in MemoryConfig.__dataclass_fields__
        cfg = get_memory_config({"memory": {"embedding_device": "cpu"}})
        assert not hasattr(cfg, "embedding_device")
        assert "embedding_device" not in cfg.to_dict()


class TestTheStartupLogSources:
    def test_a_node_device_names_config_ini(self, caplog):
        memory.set_node_embedding_device("cpu")
        with caplog.at_level(logging.INFO, logger=memory.log.name):
            memory.get_embedding_provider(model_name="test/log-a")
        assert any("decided by [memory] embedding_device in config.ini" in r.getMessage()
                   for r in caplog.records)

    def test_auto_names_the_automatic_choice(self, caplog):
        with caplog.at_level(logging.INFO, logger=memory.log.name):
            memory.get_embedding_provider(model_name="test/log-b")
        assert any("decided by the automatic choice (cuda, then mps, then cpu)"
                   in r.getMessage() for r in caplog.records)

    def test_the_profile_source_is_gone_from_the_module(self):
        src = Path(memory.__file__).read_text(encoding="utf-8")
        assert "the first agent profile to ask" not in src


# --- the one-startup migration of the profile copies -------------------------


def _migration_world(tmp_path, profiles, ini="[memory]\nembedding_device = auto\n"):
    """A Settings on its own config.ini and a ContextFirewall on its own rules file.

    The snapshots are taken after the firewall is built: its own load-time
    reconciliation (tool-key seeding) may write the file once, and what is under
    test here is what the migration writes, not that.
    """
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.ini").write_text(ini, encoding="utf-8")
    settings = Settings(home)
    rules_path = tmp_path / "privacy_rules.json"
    rules_path.write_text(json.dumps({
        "dpc_agent": {"enabled": True, "memory": {"enabled": True}},
        "agent_profiles": profiles,
    }), encoding="utf-8")
    firewall = ContextFirewall(rules_path)
    return settings, firewall, {
        "ini": (home / "config.ini").read_text(encoding="utf-8"),
        "rules": rules_path.read_text(encoding="utf-8"),
    }


def _rules_of(path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestTheMigrationOfTheProfileCopies:
    def test_it_moves_the_value_when_the_node_says_auto(self, tmp_path, caplog):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_x": {"memory": {"enabled": True, "embedding_device": "cpu"}},
        })
        with caplog.at_level(logging.INFO, logger="dpc_client_core.background_models_service"):
            migrate_profile_embedding_devices(settings, firewall)
        assert settings.get_embedding_device() == "cpu"
        assert settings.get("memory", "embedding_device") == "cpu"
        assert any("Moved cpu from profile agent_x into [memory] embedding_device, "
                   "and retired the key from 1 profile(s)" in r.getMessage()
                   for r in caplog.records)

    def test_it_keeps_the_node_value_when_it_names_one(self, tmp_path, caplog):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_x": {"memory": {"embedding_device": "mps"}},
        }, ini="[memory]\nembedding_device = cuda\n")
        with caplog.at_level(logging.INFO, logger="dpc_client_core.background_models_service"):
            migrate_profile_embedding_devices(settings, firewall)
        assert settings.get_embedding_device() == "cuda"
        assert any("The node setting cuda stands, the key retired from 1 profile(s)"
                   in r.getMessage() for r in caplog.records)

    def test_the_first_profile_in_file_order_wins_with_one_warning(self, tmp_path, caplog):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_a": {"memory": {"embedding_device": "cpu"}},
            "agent_b": {"memory": {"embedding_device": "cuda"}},
        })
        with caplog.at_level(logging.INFO, logger="dpc_client_core.background_models_service"):
            migrate_profile_embedding_devices(settings, firewall)
        assert settings.get_embedding_device() == "cpu"
        warned = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warned) == 1
        assert "agent_a=cpu" in warned[0].getMessage()
        assert "agent_b=cuda" in warned[0].getMessage()
        assert any("Moved cpu from profile agent_a" in r.getMessage() for r in caplog.records)

    def test_it_retires_the_key_from_every_profile_and_leaves_other_keys_alone(self, tmp_path):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_a": {"memory": {"enabled": True, "embedding_device": "cpu",
                                   "max_recall_results": 3},
                        "sandbox_extensions": {"read_only": ["C:/tmp"]}},
            "agent_b": {"memory": {"active_recall": False, "embedding_device": "cuda"}},
            "agent_c": {"memory": {"enabled": True}},  # never held the key
        })
        migrate_profile_embedding_devices(settings, firewall)
        profiles = _rules_of(firewall.access_file_path)["agent_profiles"]
        assert "embedding_device" not in profiles["agent_a"]["memory"]
        assert "embedding_device" not in profiles["agent_b"]["memory"]
        assert profiles["agent_a"]["memory"] == {"enabled": True, "max_recall_results": 3}
        assert profiles["agent_b"]["memory"] == {"active_recall": False}
        assert profiles["agent_c"] == {"memory": {"enabled": True}}
        assert profiles["agent_a"]["sandbox_extensions"] == {"read_only": ["C:/tmp"]}
        assert _rules_of(firewall.access_file_path)["dpc_agent"]["memory"] == {"enabled": True}

    def test_a_second_start_finds_nothing_to_do_and_writes_nothing(self, tmp_path):
        settings, firewall, before = _migration_world(tmp_path, {
            "agent_x": {"memory": {"embedding_device": "cpu"}},
        })
        migrate_profile_embedding_devices(settings, firewall)
        ini_after_first = (tmp_path / "home" / "config.ini").read_text(encoding="utf-8")
        rules_after_first = firewall.access_file_path.read_text(encoding="utf-8")

        migrate_profile_embedding_devices(settings, firewall)

        assert (tmp_path / "home" / "config.ini").read_text(encoding="utf-8") == ini_after_first
        assert firewall.access_file_path.read_text(encoding="utf-8") == rules_after_first
        assert settings.get_embedding_device() == "cpu", "the first run's move survives"

    def test_it_writes_nothing_when_no_profile_holds_the_key(self, tmp_path):
        settings, firewall, before = _migration_world(tmp_path, {
            "agent_x": {"memory": {"enabled": True}},
        })
        migrate_profile_embedding_devices(settings, firewall)
        assert (tmp_path / "home" / "config.ini").read_text(encoding="utf-8") == before["ini"]
        assert firewall.access_file_path.read_text(encoding="utf-8") == before["rules"]

    def test_a_config_ini_that_cannot_be_written_stops_no_start_and_keeps_the_copies(
            self, tmp_path, caplog, monkeypatch):
        settings, firewall, before = _migration_world(tmp_path, {
            "agent_x": {"memory": {"embedding_device": "cpu"}},
        })

        def refused(*_args, **_kwargs):
            raise PermissionError("config.ini is held by another process")

        monkeypatch.setattr(config_file, "write_text", refused)
        with caplog.at_level(logging.ERROR, logger="dpc_client_core.background_models_service"):
            migrate_profile_embedding_devices(settings, firewall)  # must not raise

        failed = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(failed) == 1, failed
        assert "Could not move cpu from profile agent_x" in failed[0]
        assert "PermissionError: config.ini is held by another process" in failed[0]
        assert "the copies stay for the next start" in failed[0]
        # Not moved on disk, so not retired: the next start finds the copy and tries again.
        assert firewall.access_file_path.read_text(encoding="utf-8") == before["rules"]
        assert "embedding_device" in _rules_of(firewall.access_file_path)["agent_profiles"]["agent_x"]["memory"]
        # The setter changes memory before it writes, so this run uses the device all the same.
        assert settings.get_embedding_device() == "cpu"

    def test_a_rules_file_that_cannot_be_written_stops_no_start(self, tmp_path, caplog, monkeypatch):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_x": {"memory": {"embedding_device": "cpu"}},
        })

        def refused(*_args, **_kwargs):
            raise PermissionError("privacy_rules.json is read-only")

        monkeypatch.setattr(ContextFirewall, "_replace_rules_file", refused)
        with caplog.at_level(logging.ERROR, logger="dpc_client_core.background_models_service"):
            migrate_profile_embedding_devices(settings, firewall)  # must not raise

        # The move into config.ini is done and stands; only the retirement is left for the next start.
        assert settings.get_embedding_device() == "cpu"
        assert "embedding_device = cpu" in (tmp_path / "home" / "config.ini").read_text(encoding="utf-8")
        failed = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(failed) == 1, failed
        assert "Could not retire memory.embedding_device from the agent profiles" in failed[0]
        assert "PermissionError: privacy_rules.json is read-only" in failed[0]
        assert "config.ini keeps what was written above, the copies stay for the next start" in failed[0]
        assert "embedding_device" in _rules_of(firewall.access_file_path)["agent_profiles"]["agent_x"]["memory"]

    def test_the_hand_over_sees_the_migrated_value(self, tmp_path, fake_loader):
        settings, firewall, _ = _migration_world(tmp_path, {
            "agent_x": {"memory": {"embedding_device": "cpu"}},
        })
        migrate_profile_embedding_devices(settings, firewall)
        # What service start passes to the memory module after the migration.
        memory.set_node_embedding_device(settings.get_embedding_device())
        provider = memory.get_embedding_provider(model_name="test/handover-a")
        assert provider.device == "cpu"
        provider._load_model()
        assert fake_loader["device"] == "cpu"


# --- the form's status line: embedding_device_in_use --------------------------


class _RecordingApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, event_name, payload):
        self.events.append((event_name, payload))


class TestEmbeddingDeviceInUse:
    def _service(self, tmp_path):
        return BackgroundModelsService(settings=Settings(tmp_path), local_api=_RecordingApi())

    @pytest.mark.asyncio
    async def test_it_is_none_before_the_model_loads_and_imports_no_torch(self, tmp_path, monkeypatch):
        # An unloaded provider in the singleton (auto, nothing resolved yet).
        memory._singleton_providers["test/inuse-a"] = memory.EmbeddingProvider(
            model_name="test/inuse-a")
        # Any touch of torch through this path must blow up rather than quietly
        # resolve: reading the attribute is the whole point of the field.
        bomb = types.ModuleType("torch")
        bomb.__getattr__ = lambda name: (_ for _ in ()).throw(
            AssertionError("resolving auto must not import torch before first use"))
        monkeypatch.setitem(sys.modules, "torch", bomb)

        config = await self._service(tmp_path).get_background_model_config()

        assert config["status"] == "success"
        assert config["embedding_device_in_use"] is None
        assert config["embedding_device"] == "auto"

    @pytest.mark.asyncio
    async def test_it_is_the_loaded_providers_device_after_the_first_use(self, tmp_path):
        provider = memory.EmbeddingProvider(model_name="test/inuse-b", device="cuda")
        provider._model = object()  # loaded in this run; no model file, no torch
        memory._singleton_providers["test/inuse-b"] = provider

        config = await self._service(tmp_path).get_background_model_config()

        assert config["embedding_device_in_use"] == "cuda"
