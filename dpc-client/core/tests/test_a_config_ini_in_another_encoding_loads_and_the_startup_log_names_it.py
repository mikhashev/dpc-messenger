"""A config.ini in another encoding loads, and the startup log names what decided.

`__init__` used to read the file in the locale's encoding and crash the constructor
on a UnicodeDecodeError (R): a file in UTF-8 with Cyrillic on a cp1251 machine (or
the other way round) never reached the backup path. `config_file.read_text` now
decodes UTF-8 first and falls back once to the locale's preferred encoding, and a
file in neither goes the way of an unparsable file — backup plus defaults — instead
of crashing. The next write stores UTF-8, whatever the file was read as, and the
startup INFO line names the path, the encoding, the newline convention and the two
counts (the owner asked for the startup log to name what decided).
"""

import locale
import logging

import pytest

from dpc_client_core.settings import Settings


@pytest.fixture
def cp1251_machine(monkeypatch):
    """A machine whose locale encoding is cp1251, so the one fallback is not UTF-8
    again (this developer's Python runs with UTF-8 as the preferred encoding)."""
    monkeypatch.setattr(locale, "getpreferredencoding", lambda do_setlocale=True: "cp1251")


def _read_text(home):
    return (home / "config.ini").read_text(encoding="utf-8")


def _write_bytes(home, data: bytes) -> None:
    (home / "config.ini").write_bytes(data)


class TestAFallbackEncoding:
    def test_a_cp1251_file_with_a_cyrillic_value_loads_and_moves_to_utf8(
            self, tmp_path, cp1251_machine):
        body = ("[turn]\nusername = \u041c\u0438\u0445\u0430\u0438\u043b\n"
                "\n[hub]\nurl = http://localhost:8000\n").encode("cp1251")
        _write_bytes(tmp_path, body)

        settings = Settings(tmp_path)

        assert settings.get("turn", "username") == "\u041c\u0438\u0445\u0430\u0438\u043b"
        (tmp_path / "config.ini").read_bytes().decode("utf-8")  # the seed wrote it back UTF-8

        settings.set("turn", "credential", "\u043f\u0430\u0440\u043e\u043b\u044c")
        raw = (tmp_path / "config.ini").read_bytes()
        raw.decode("utf-8")  # raises if the write was not UTF-8
        assert "\u043f\u0430\u0440\u043e\u043b\u044c".encode("utf-8") in raw

    def test_the_fallback_names_itself_in_one_warning(self, tmp_path, caplog, cp1251_machine):
        body = "[turn]\nusername = \u041c\u0438\u0445\u0430\u0438\u043b\n".encode("cp1251")
        _write_bytes(tmp_path, body)

        with caplog.at_level(logging.WARNING, logger="dpc_client_core.config_file"):
            Settings(tmp_path)

        # One warning per read of the file, and this start reads it twice: the load,
        # then the seed of the missing keys (which writes it back UTF-8, so a second
        # start is quiet). Both lines say the same thing and name the encoding.
        warnings = [r for r in caplog.records
                    if "is not UTF-8" in r.getMessage()]
        assert [r.getMessage() for r in warnings] == [
            "config.ini is not UTF-8, read as cp1251; the next write stores UTF-8"] * len(warnings)
        assert 1 <= len(warnings) <= 2, [r.getMessage() for r in warnings]


class TestAFileInNeitherEncoding:
    def test_it_goes_the_way_of_an_unparsable_file_not_a_crash(self, tmp_path, caplog):
        broken = bytes([0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88])
        _write_bytes(tmp_path, b"[hub]\nurl = http://localhost:8000\nusername = " + broken + b"\n")

        settings = Settings(tmp_path)  # must not raise

        assert settings.get_hub_url() == "http://localhost:8000", "the defaults apply"
        assert (tmp_path / "config.ini.bak").exists(), "the unreadable file was backed up"


class TestTheStartupLine:
    def test_it_names_the_path_the_encoding_the_newline_and_the_counts(self, tmp_path, caplog):
        (tmp_path / "config.ini").write_bytes(
            b"[hub]\r\nurl = http://localhost:8000\r\n\r\n[turn]\r\nusername = a%%b\r\n")
        with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
            Settings(tmp_path)

        line = next(r.getMessage() for r in caplog.records if "decided" in r.getMessage())
        assert str(tmp_path / "config.ini") in line
        assert "utf-8" in line
        assert "'\\r\\n'" in line, "the newline convention is named"
        assert "1 doubled percent" in line, f"the un-doubled count is named: {line}"
        seeded = int(line.split(" keys seeded")[0].rsplit(" ", 1)[-1])
        assert seeded > 0, "the seeded count is named"

    def test_a_zero_count_is_still_on_the_line(self, tmp_path, caplog):
        (tmp_path / "config.ini").write_bytes(
            b"[hub]\nurl = http://localhost:8000\n"
            b"\n[memory]\nidle_unload_s = 1\n"
            b"\n[local_transcription]\n" +
            b"".join(b"%s = 1\n" % key for key in (
                b"idle_unload_s", b"queue_wait_s", b"cpu_max_s", b"cpu_max_audio_s",
                b"cpu_contention_factor", b"max_duration_seconds")) +
            b"\n[music]\nauto_align_lyrics = true\ndefault_engine = yue2\n"
            b"\n[comfyui]\nidle_unload_s = 1\napi_url = http://127.0.0.1:8188\nqueue_poll_s = 5\n"
            b"install_dir =\npython =\nextra_args =\n"
            b"\n[knowledge_graph]\ngliner_idle_unload_s = 1\n"
            b"\n[background_models]\nmodel_child = false\nwhisper_idle_s = 30\ngliner_idle_s = 30\nembedding_idle_s = 30\n"
            b"\n[local_engines]\nmin_free_ram_mib = 2048\nmin_free_commit_mib = 4096\nmin_free_cpu_cores = 1\n"
            b"\n[dpc_agent]\nunbacked_claim_return_round = true\n")
        with caplog.at_level(logging.INFO, logger="dpc_client_core.settings"):
            Settings(tmp_path)

        line = next(r.getMessage() for r in caplog.records if "decided" in r.getMessage())
        assert "0 keys seeded" in line and "0 doubled percents" in line, line
