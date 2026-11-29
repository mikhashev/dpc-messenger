"""`Settings.reload()` still merges: a key deleted on disk keeps its in-memory value.

The docstring of `reload` has said so since Johnny's 2026-08-23 review of the alias
inventory, and variant B made the limit load-bearing: a hand deletion survives the
next save, and the running backend forgets the key only at a restart (the start-up
copy is not replaced by what a save re-reads). This pins the documented behaviour so
the day someone makes reload replace, they say so here.
"""

from dpc_client_core.settings import Settings


def test_a_key_deleted_on_disk_keeps_its_in_memory_value(tmp_path):
    settings = Settings(tmp_path)
    settings.set("turn", "username", "kept-in-memory")
    config_ini = tmp_path / "config.ini"
    lines = [line for line in config_ini.read_text(encoding="utf-8").splitlines()
             if line.strip() != "username = kept-in-memory"]
    config_ini.write_text("\n".join(lines) + "\n", encoding="utf-8")

    settings.reload()

    assert settings.get("turn", "username") == "kept-in-memory", \
        "reload forgot a key the file no longer holds (it replaces, not merges)"
    assert "username" not in Settings(tmp_path)._config["turn"], \
        "a restart does forget it — only reload merges"


def test_a_value_changed_on_disk_is_seen_after_a_reload(tmp_path):
    settings = Settings(tmp_path)
    settings.set("turn", "username", "old")
    config_ini = tmp_path / "config.ini"
    config_ini.write_text(
        config_ini.read_text(encoding="utf-8").replace("username = old", "username = new"),
        encoding="utf-8")

    settings.reload()

    assert settings.get("turn", "username") == "new"
