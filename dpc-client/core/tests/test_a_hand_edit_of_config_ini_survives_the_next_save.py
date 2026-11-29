"""A hand edit of config.ini survives the next save from the UI (variant B).

Until this card every setter wrote the whole start-up copy of the file over the
disk, so a value the owner changed by hand while the backend ran was silently
undone by the next save, and a key they deleted came back with it. The owner
chose variant B: before any write the file is re-read from disk and only the
needed value is changed. Comments are still lost on a write — keeping them is
variant C, a separate card.
"""

import configparser
import os
import threading

import pytest

from dpc_client_core import config_file
from dpc_client_core.settings import Settings


def _read(home) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(home / "config.ini", encoding="utf-8")
    return parser


def _write(home, text: str) -> None:
    (home / "config.ini").write_text(text, encoding="utf-8", newline="")


def _old_config(home) -> None:
    _write(home, "[hub]\nurl = http://localhost:8000\n\n[p2p]\nlisten_port = 8888\n")


def test_a_hand_edit_survives_the_next_save_and_a_deleted_key_stays_absent(tmp_path):
    settings = Settings(tmp_path)
    settings.set("p2p", "listen_port", "9999")
    config_ini = tmp_path / "config.ini"

    # A hand edit made while the backend runs: another port, and one key deleted.
    lines = [line.replace("listen_port = 9999", "listen_port = 7777")
             for line in config_ini.read_text(encoding="utf-8").splitlines()]
    lines = [line for line in lines if line.strip() != "url = http://localhost:8000"]
    _write(tmp_path, "\n".join(lines) + "\n")

    # Any real form setter: it must change only its own key.
    settings.set_history_sync_settings(True)

    after = _read(tmp_path)
    assert after["p2p"]["listen_port"] == "7777", "the hand-made port was overwritten"
    assert "url" not in after["hub"], "the deleted key came back"
    assert after["history"]["reject_unsigned"] == "true", "the form's own key was not written"


def test_the_start_up_copy_keeps_its_own_value_until_a_restart(tmp_path):
    """Variant B's documented limit: the running backend's memory is not replaced by
    what was re-read — a hand edit reaches it only at a restart or a reload()."""
    settings = Settings(tmp_path)
    settings.set("p2p", "listen_port", "9999")
    _write(tmp_path, (tmp_path / "config.ini").read_text(encoding="utf-8")
           .replace("listen_port = 9999", "listen_port = 7777"))

    settings.set_history_sync_settings(True)

    assert settings.get("p2p", "listen_port") == "9999", "memory was replaced by the re-read"
    assert Settings(tmp_path).get("p2p", "listen_port") == "7777"


class TestTheFilesShapeIsKept:
    def test_a_crlf_file_stays_crlf_and_an_lf_file_stays_lf(self, tmp_path):
        for newline in ("\r\n", "\n"):
            home = tmp_path / ("home-crlf" if newline == "\r\n" else "home-lf")
            home.mkdir()
            _old_config(home)
            raw = (home / "config.ini").read_bytes()
            if newline == "\r\n":
                raw = raw.replace(b"\n", b"\r\n")
            (home / "config.ini").write_bytes(raw)

            settings = Settings(home)
            settings.set("p2p", "listen_port", "9999")
            after = (home / "config.ini").read_bytes()
            lines = after.split(b"\n")[:-1]
            if newline == "\r\n":
                assert all(line.endswith(b"\r") for line in lines), (newline, after)
            else:
                assert b"\r" not in after, (newline, after)
            assert b"listen_port = 9999" in after

    def test_a_file_missing_at_write_time_gets_the_platform_newlines(self, tmp_path):
        settings = Settings(tmp_path)
        (tmp_path / "config.ini").unlink()  # deleted by hand while the backend runs

        settings.set("p2p", "listen_port", "9999")

        after = (tmp_path / "config.ini").read_bytes()
        assert b"listen_port = 9999" in after
        assert os.linesep.encode() in after or b"\n" in after
        if os.linesep == "\r\n":
            assert after.count(b"\r\n") == len(after.split(b"\n")) - 1, \
                "a new file mixes newline conventions"


class TestTwoWritersAtOnce:
    def test_two_threads_setting_different_keys_both_land(self, tmp_path):
        settings = Settings(tmp_path)
        settings.set("p2p", "listen_port", "8888")
        barrier = threading.Barrier(2)

        def save(key: str, value: str) -> None:
            barrier.wait()  # start together: without a lock one re-read can lose the other
            settings.set("turn", key, value)

        threads = [threading.Thread(target=save, args=(key, value))
                   for key, value in (("username", "first"), ("credential", "second"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        after = _read(tmp_path)
        assert after["turn"]["username"] == "first"
        assert after["turn"]["credential"] == "second"


class TestAFailedReplace:
    def test_the_old_file_stands_and_the_temp_is_removed(self, tmp_path, monkeypatch):
        settings = Settings(tmp_path)
        before = (tmp_path / "config.ini").read_bytes()

        real_replace = os.replace

        def refusing_replace(src, dst):
            raise PermissionError("a reader holds the file")

        monkeypatch.setattr(os, "replace", refusing_replace)
        with pytest.raises(PermissionError):
            settings.set("p2p", "listen_port", "9999")
        monkeypatch.setattr(os, "replace", real_replace)

        assert (tmp_path / "config.ini").read_bytes() == before, "a failed write changed the file"
        leftovers = [name for name in os.listdir(tmp_path) if name.startswith("config.ini.")]
        assert leftovers == [], f"temp files left behind: {leftovers}"


class TestAFileThatStopsParsingBetweenReads:
    def test_it_is_copied_to_bak_not_silently_overwritten(self, tmp_path, caplog):
        settings = Settings(tmp_path)
        broken = "this is not an ini file at all\n[hub\n"
        _write(tmp_path, broken)

        settings.set("p2p", "listen_port", "9999")

        assert (tmp_path / "config.ini.bak").read_text(encoding="utf-8") == broken
        assert _read(tmp_path)["p2p"]["listen_port"] == "9999"
        assert "could not be read before a write" in caplog.text

    def test_the_bak_is_replaced_when_a_second_write_finds_it_broken_again(self, tmp_path):
        settings = Settings(tmp_path)
        _write(tmp_path, "broken the first time\n")
        settings.set("p2p", "listen_port", "9999")
        _write(tmp_path, "broken the second time\n")

        settings.set("p2p", "listen_port", "8888")

        assert (tmp_path / "config.ini.bak").read_text(encoding="utf-8") == "broken the second time\n"
        assert _read(tmp_path)["p2p"]["listen_port"] == "8888"


def test_an_empty_file_at_write_time_takes_the_change(tmp_path):
    """A file truncated to nothing by a crash still parses (as nothing): the write
    proceeds on the file, not on the start-up copy."""
    settings = Settings(tmp_path)
    settings.set("p2p", "listen_port", "9999")
    _write(tmp_path, "")

    settings.set("turn", "username", "u")

    after = _read(tmp_path)
    assert after["turn"]["username"] == "u"
    # Only the new key was added: the start-up copy's defaults did not come back.
    assert after.sections() == ["turn"]
