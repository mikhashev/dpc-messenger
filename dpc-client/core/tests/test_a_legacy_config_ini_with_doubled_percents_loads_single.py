"""A legacy config.ini with doubled percents loads with single ones.

The writers used to double every '%' ('%' -> '%%') so configparser's
interpolation would not eat it; interpolation is off now, and a file written by
those writers would read back doubled forever. At load (`__init__` and
`reload`) a file WITHOUT the mark is un-doubled once — in memory, and in the
file itself together with the mark, so the next start does not un-double again
(the once-per-file behaviour is pinned by
test_a_doubled_percent_is_un_doubled_once_and_then_a_mark_says_so) — and the
value reads right. A '%%' in a key outside the table — a JSON value may
legitimately hold one — is left exactly as written and named in a warning.
"""

import logging

from dpc_client_core.settings import Settings, _PERCENT_LITERAL_KEYS

DOUBLED = "a%%(x)s%%b"
SINGLE = "a%(x)s%b"


def _legacy(home, telegram_extra: str = "") -> None:
    (home / "config.ini").write_text(
        "[hub]\nurl = http://localhost:8000\n\n"
        "[turn]\nusername = " + DOUBLED + "\nservers = stun:a%%b\n\n"
        "[telegram]\nbot_token = tok%%en\n" + telegram_extra,
        encoding="utf-8")


def test_a_doubled_percent_in_a_tabled_key_loads_single(tmp_path):
    _legacy(tmp_path)
    settings = Settings(tmp_path)
    assert settings.get("turn", "username") == SINGLE
    assert settings.get("turn", "servers") == "stun:a%b"
    assert settings.get("telegram", "bot_token") == "tok%en"


def test_the_next_write_of_the_key_stores_it_single_and_leaves_the_rest_alone(tmp_path):
    _legacy(tmp_path)
    settings = Settings(tmp_path)
    assert settings.get("turn", "username") == SINGLE

    # The next write of THAT key stores a single percent...
    settings.set("turn", "username", settings.get("turn", "username"))
    raw = (tmp_path / "config.ini").read_text(encoding="utf-8")
    assert "username = " + SINGLE in raw
    # ...and a save of some other key does not rewrite it either way (variant B:
    # only the needed value is changed; a hand edit survives the next save).
    settings.set_history_sync_settings(True)
    raw = (tmp_path / "config.ini").read_text(encoding="utf-8")
    assert "username = " + SINGLE in raw
    # The first start already rewrote the file once with every un-doubled value
    # and the mark, so the key the save did not touch is single on disk too.
    assert "servers = stun:a%b" in raw, "a key the save did not touch is not rewritten"
    # And a fresh load does not un-double anything further (the mark says once).
    assert Settings(tmp_path).get("turn", "username") == SINGLE


def test_a_doubled_percent_outside_the_table_is_left_as_written(tmp_path, caplog):
    json_value = '{"chat:1": "a%%b"}'
    _legacy(tmp_path, telegram_extra="last_update_id = " + json_value + "\n")
    with caplog.at_level(logging.WARNING, logger="dpc_client_core.settings"):
        settings = Settings(tmp_path)
    assert settings.get("telegram", "last_update_id") == json_value
    warned = [r for r in caplog.records if "outside _PERCENT_LITERAL_KEYS" in r.getMessage()]
    assert warned and "last_update_id" in warned[0].getMessage()

    settings.set("telegram", "last_update_id", json_value)
    assert '"a%%b"' in (tmp_path / "config.ini").read_text(encoding="utf-8"), \
        "a JSON value's doubled percent is not rewritten"


def test_reload_migrates_too(tmp_path):
    _legacy(tmp_path)
    settings = Settings(tmp_path)
    (tmp_path / "config.ini").write_text(
        "[hub]\nurl = http://localhost:8000\n\n[turn]\nusername = " + DOUBLED + "\n",
        encoding="utf-8")
    settings.reload()
    assert settings.get("turn", "username") == SINGLE


def test_the_table_is_not_empty_and_holds_only_pairs_of_strings():
    assert len(_PERCENT_LITERAL_KEYS) >= 20
    assert all(len(pair) == 2 and all(isinstance(part, str) for part in pair)
               for pair in _PERCENT_LITERAL_KEYS)
