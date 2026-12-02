"""A doubled percent is un-doubled once, and then a mark in config.ini says so.

The migration of the legacy doubling (`%%` -> `%`) ran at every load with nothing
recording that it ran, so a person who typed `a%%b` (a TURN username, a token) got
`a%%b` in the same run and `a%b` after a restart, and a `%%` in a key nobody saved
again stayed doubled on disk forever (CC's review of the config.ini variant B,
2026-11-29). It now runs ONCE PER FILE: the mark (`[meta] config_version = 1`, the
owner's choice of 2026-11-29) is written into config.ini itself, so a
file brought from another machine or restored from a copy comes without it and is
migrated, while after the mark a `%%` in a tabled key is a literal that stays as
typed across restarts. Nothing to migrate appends only the mark lines — every other
line, comment and newline convention of the file stays; something to migrate
rewrites the whole file once (comments not kept, as on any save) so the un-doubled
values reach the disk together with the mark.
"""

import logging

from dpc_client_core import config_file
from dpc_client_core.settings import (
    Settings, _MARK_KEY, _MARK_SECTION, _MARK_VALUE, _SEEDED_KEYS,
)


def _write(home, text: str) -> None:
    (home / "config.ini").write_text(text, encoding="utf-8", newline="")


def _legacy(home, seeded: bool = False) -> None:
    """A config.ini from the doubling days: `a%%b` in a tabled key, no mark. With
    `seeded`, every `_SEEDED_KEYS` key is present too, so the seed writes nothing
    and the file's only writer is the migration."""
    lines = ["[hub]", "url = http://localhost:8000", "", "[turn]", "username = a%%b"]
    if seeded:
        by_section: dict = {}
        for (section, key), (value, _comment) in _SEEDED_KEYS.items():
            by_section.setdefault(section, []).append(f"{key} = {value}")
        for section, keys in sorted(by_section.items()):
            lines += ["", f"[{section}]"] + keys
    _write(home, "\n".join(lines) + "\n")


def _read(home) -> str:
    # Bytes, decoded: read_text would fold CRLF to LF and hide the convention.
    return (home / "config.ini").read_bytes().decode("utf-8")


def _startup_line(caplog) -> str:
    return next(r.getMessage() for r in caplog.records if "decided" in r.getMessage())


def test_a_doubled_percent_typed_after_the_mark_survives_a_restart(tmp_path):
    """CC's probe: a `%%` the person typed into a marked file is not a legacy
    doubling to un-double — the next start reads it exactly as it was saved."""
    settings = Settings(tmp_path)
    settings.set("turn", "username", "a%%b")

    assert Settings(tmp_path).get("turn", "username") == "a%%b"


def test_a_legacy_file_is_migrated_once_and_the_second_start_un_doubles_nothing(
        tmp_path, caplog):
    _legacy(tmp_path)
    with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
        first = Settings(tmp_path)
    assert first.get("turn", "username") == "a%b"
    raw = _read(tmp_path)
    assert "username = a%b" in raw, "the un-doubled value reached the disk"
    assert f"[{_MARK_SECTION}]" in raw and f"{_MARK_KEY} = {_MARK_VALUE}" in raw, \
        "the file was marked as migrated"

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
        second = Settings(tmp_path)
    assert second.get("turn", "username") == "a%b", "a marked file still reads single"
    assert "0 doubled percents" in _startup_line(caplog), "the second start un-doubled nothing"


def test_a_file_with_nothing_to_migrate_gains_only_the_mark_lines(tmp_path, caplog):
    from dpc_client_core.settings import _SEEDED_KEYS

    lines = ["# D-PC Client Configuration", "", "[hub]",
             "url = http://localhost:8000  # the hub"]
    seeded_by_section: dict[str, list[tuple[str, str]]] = {}
    for (section, key), (value, _comment) in _SEEDED_KEYS.items():
        seeded_by_section.setdefault(section, []).append((key, value))
    for section, pairs in seeded_by_section.items():
        lines += ["", f"[{section}]"]
        lines += [f"{key} = {value}" for key, value in pairs]
    text = "\r\n".join(lines) + "\r\n"  # the file's own convention is CRLF
    (tmp_path / "config.ini").write_bytes(text.encode("utf-8"))

    with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
        Settings(tmp_path)

    # The old text plus the appended mark lines: every other byte, comment included,
    # and the CRLF convention are kept.
    assert _read(tmp_path) == text + f"\r\n[{_MARK_SECTION}]\r\n{_MARK_KEY} = {_MARK_VALUE}\r\n"
    assert "0 doubled percents" in _startup_line(caplog)


def test_reload_migrates_a_replaced_legacy_file(tmp_path):
    settings = Settings(tmp_path)
    _write(tmp_path, "[hub]\nurl = http://localhost:8000\n\n[turn]\nusername = a%%b\n")

    settings.reload()

    assert settings.get("turn", "username") == "a%b"
    raw = _read(tmp_path)
    assert "username = a%b" in raw and f"{_MARK_KEY} = {_MARK_VALUE}" in raw


def test_reload_keeps_a_marked_files_doubled_percent_as_typed(tmp_path):
    settings = Settings(tmp_path)
    settings.set("turn", "username", "a%%b")

    settings.reload()

    assert settings.get("turn", "username") == "a%%b"


def test_a_brand_new_config_carries_the_mark_from_the_start(tmp_path):
    Settings(tmp_path)
    raw = _read(tmp_path)
    assert f"[{_MARK_SECTION}]" in raw and f"{_MARK_KEY} = {_MARK_VALUE}" in raw, \
        "a fresh install never migrates"


def test_a_mark_that_cannot_be_written_is_one_warning_and_memory_still_migrated(
        tmp_path, monkeypatch, caplog):
    _legacy(tmp_path, seeded=True)  # the seed has nothing to write: only the mark is refused

    def refusing(path, text):
        raise OSError("read-only")

    monkeypatch.setattr(config_file, "write_text", refusing)
    with caplog.at_level(logging.WARNING, logger="dpc_client_core.settings"):
        settings = Settings(tmp_path)  # must not raise

    assert settings.get("turn", "username") == "a%b", "memory keeps the un-doubled values"
    assert "a%%b" in _read(tmp_path), "the file stands as it was"
    warnings = [r.getMessage() for r in caplog.records
                if "percent-migration mark" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in caplog.records]


def test_a_migration_that_rewrites_the_file_says_so_and_the_comments_are_gone(
        tmp_path, caplog):
    (tmp_path / "config.ini").write_bytes(
        b"# my careful comment\r\n[turn]\r\nusername = a%%b\r\n")
    with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
        Settings(tmp_path)

    raw = _read(tmp_path)
    assert "# my careful comment" not in raw, "a rewrite goes through the serialiser"
    assert "username = a%b" in raw and f"{_MARK_KEY} = {_MARK_VALUE}" in raw
    rewrote = [r.getMessage() for r in caplog.records if "rewritten once" in r.getMessage()]
    assert len(rewrote) == 1, [r.getMessage() for r in caplog.records]
    assert "wrote 1 keys" in rewrote[0], "the line names how many keys went single"
