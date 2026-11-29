"""A config.ini that starts with a UTF-8 byte-order mark loads; it is not replaced.

Notepad's "UTF-8 with BOM" and Windows PowerShell's `Out-File -Encoding UTF8` put
U+FEFF at the head of the file. `config_file._decode` read it as plain UTF-8, so
the mark stayed at the head of the first line and configparser saw no section
header there (MissingSectionHeaderError): `Settings` went the way of a file that
does not parse — the file to config.ini.bak, the defaults in its place, and the
next save wrote the defaults over what the person had set (CC's review of the
config.ini variant B, 2026-11-29). Decoded as `utf-8-sig` the mark is dropped
when it is there and a file without one reads exactly as before. The group chat
bridge reads the file with a parser of its own and reads the same way.
"""

import codecs
import logging
import importlib

from dpc_client_core import config_file
from dpc_client_core.settings import Settings

BOM = codecs.BOM_UTF8
MARKED = BOM + "[turn]\r\nusername = Misha\r\n\r\n[hub]\r\nurl = http://localhost:8000\r\n".encode("utf-8")


def _write_marked(home) -> None:
    (home / "config.ini").write_bytes(MARKED)


class TestAFileWithAMark:
    def test_the_values_survive_the_start_and_nothing_is_backed_up(self, tmp_path):
        _write_marked(tmp_path)

        settings = Settings(tmp_path)

        assert settings.get("turn", "username") == "Misha"
        assert settings.get_hub_url() == "http://localhost:8000"
        assert not (tmp_path / "config.ini.bak").exists(), "a marked file is not an unreadable one"

    def test_the_startup_line_names_how_the_file_was_read(self, tmp_path, caplog):
        _write_marked(tmp_path)
        with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
            Settings(tmp_path)

        line = next(r.getMessage() for r in caplog.records if "decided" in r.getMessage())
        assert "read as utf-8-sig" in line, line

    def test_a_file_without_a_mark_is_still_read_as_utf8(self, tmp_path, caplog):
        (tmp_path / "config.ini").write_bytes(MARKED[len(BOM):])
        with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
            Settings(tmp_path)

        line = next(r.getMessage() for r in caplog.records if "decided" in r.getMessage())
        assert "read as utf-8," in line, line


class TestASaveAfterThat:
    def test_it_changes_only_its_key_and_the_file_stays_utf8_with_its_newlines(self, tmp_path):
        _write_marked(tmp_path)
        settings = Settings(tmp_path)

        settings.set("turn", "credential", "\u043f\u0430\u0440\u043e\u043b\u044c")

        raw = (tmp_path / "config.ini").read_bytes()
        raw.decode("utf-8")  # the write stores UTF-8
        assert not raw.startswith(BOM), "the mark is not written back"
        assert b"\r\n" in raw, "the file's own newline convention is kept"
        assert b"username = Misha" in raw and b"url = http://localhost:8000" in raw
        assert "\u043f\u0430\u0440\u043e\u043b\u044c".encode("utf-8") in raw
        again = Settings(tmp_path)
        assert again.get("turn", "username") == "Misha"
        assert again.get("turn", "credential") == "\u043f\u0430\u0440\u043e\u043b\u044c"


class TestTheOtherReaders:
    def test_read_text_and_load_parser_drop_the_mark(self, tmp_path):
        path = tmp_path / "config.ini"
        path.write_bytes(MARKED)

        assert not config_file.read_text(path).startswith("\ufeff")
        loaded = config_file.load_parser(path)
        assert loaded.parser.sections() == ["turn", "hub"]
        assert loaded.parser.get("turn", "username") == "Misha"
        assert loaded.encoding == "utf-8-sig" and loaded.newline == "\r\n"

    def test_the_group_chat_bridge_reads_a_marked_file(self, tmp_path, monkeypatch):
        bridge = importlib.import_module("cc_group_chat_bridge")
        config = tmp_path / "config.ini"
        config.write_bytes(BOM + "[agent_chat]\ncc_display_name = Fable\n".encode("utf-8"))
        monkeypatch.setattr(bridge, "CONFIG_PATH", config)

        assert bridge._configured_display_name() == "Fable"
