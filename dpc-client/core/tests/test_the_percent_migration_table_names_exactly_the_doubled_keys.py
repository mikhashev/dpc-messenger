"""The percent migration table names exactly the keys the doubling writers doubled.

`_PERCENT_LITERAL_KEYS` exists because files written by the old writers still hold
`%%` wherever the value meant `%`. It cannot be derived from the code any more (the
doubling is gone), so this file ties it to what the setters accept instead, the same
enumeration `test_a_percent_sign_in_any_value_any_settings_form_writes` builds from
the services' own lists: every form key is offered values holding a percent in the
shapes its validation takes, every key that stores one is located in config.ini, and
the located set must equal the table. A typo in the table, a forgotten key, or a new
string key added to a form fails here — not on a user's file.
"""

import configparser
from pathlib import Path

import pytest

from dpc_client_core.settings import Settings, _PERCENT_LITERAL_KEYS
from tests.test_a_percent_sign_in_any_value_any_settings_form_writes import _cases, _set

# Every shape a %-holding value comes in, so a key whose validation refuses the plain
# string (a URL, an ICE address, a host:port seed, an existing folder) is still
# reached. All carry the distinctive "%(x)s" the location step looks for.
PROBES = [
    "a%(x)s%b",
    "http://a%(x)s%b/",
    "stun:a%(x)s%b",
    "a%(x)s%b:1234",
]


def _probe_cases(tmp_path):
    """Every (setter, section, key) that stored one of the probes, located in the file."""
    percent_dir = tmp_path / "with %(x)s"
    percent_dir.mkdir()
    probes = PROBES + [str(percent_dir)]  # a folder that exists (model_files_dir checks)
    located = set()
    for case in _cases():  # pytest.param sets: unpack the values, not the wrapper
        setter, section, key = case.values
        home = tmp_path / "homes" / f"{setter}-{section}-{key}".replace("/", "_")
        home.mkdir(parents=True)
        settings = Settings(home)
        for probe in probes:
            try:
                _set(settings, setter, section, key, probe)
            except ValueError:
                continue  # this shape is not one this key takes
            stored = _located_percent_keys(home)
            if stored:
                located |= stored
                break
    # The one string setter the forms' enumeration does not cover (it is no form).
    home = tmp_path / "homes" / "model-files-dir"
    home.mkdir()
    settings = Settings(home)
    settings.set_model_files_dir(str(percent_dir))
    located |= _located_percent_keys(home)
    return located


def _located_percent_keys(home) -> set:
    """The (section, key) pairs whose stored value holds the probe's mark."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(home / "config.ini", encoding="utf-8")
    return {(name, key)
            for name in parser.sections()
            for key, value in parser.items(name)
            if "%(x)s" in value}


def test_the_table_is_exactly_the_keys_the_setters_store_a_percent_in(tmp_path):
    located = _probe_cases(tmp_path)
    missing_from_table = located - _PERCENT_LITERAL_KEYS
    assert not missing_from_table, \
        f"keys that store a percent but are not migrated: {sorted(missing_from_table)}"
    stale_in_table = _PERCENT_LITERAL_KEYS - located
    assert not stale_in_table, \
        f"table entries no setter writes: {sorted(stale_in_table)}"


def test_a_refusal_writes_nothing_so_a_refusing_key_never_reaches_the_file(tmp_path):
    """A key whose setter refuses every %-holding value can hold no doubled legacy
    value either — that is what makes the tie above sound."""
    settings = Settings(tmp_path)
    before = (tmp_path / "config.ini").read_bytes()
    with pytest.raises(ValueError):
        settings.set_music_settings(audiocpp_port="a%(x)s%b")  # a port takes no percent
    assert (tmp_path / "config.ini").read_bytes() == before


def test_every_table_entry_un_doubles_and_no_other_key_does(tmp_path):
    """End to end: a legacy file with every tabled key doubled reads single, and the
    one key the doubling never touched keeps its doubled JSON percent."""
    by_section = {}
    for section, key in _PERCENT_LITERAL_KEYS:
        by_section.setdefault(section, []).append((key, "a%%b"))
    # The one key the doubling never touched, holding a doubled percent that is
    # legitimate (a JSON value).
    by_section.setdefault("telegram", []).append(("conversation_links", '{"1": "a%%b"}'))
    lines = []
    for section, pairs in sorted(by_section.items()):
        lines.append(f"[{section}]")
        lines += [f"{key} = {value}" for key, value in sorted(pairs)]
    (tmp_path / "config.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")

    settings = Settings(tmp_path)

    for section, key in _PERCENT_LITERAL_KEYS:
        assert settings.get(section, key) == "a%b", f"[{section}] {key} was not un-doubled"
    assert settings.get("telegram", "conversation_links") == '{"1": "a%%b"}'


def test_the_writers_comment_names_the_table():
    """The table's entries each name their writer; the naming is what a reviewer
    reads when a key moves. Checked where it lives, in settings.py's source."""
    import dpc_client_core.settings as settings_module
    source = Path(settings_module.__file__)
    if not source.exists():  # installed layouts read the table, not the source
        pytest.skip("settings.py source not readable from here")
    table_block = False
    named = 0
    for line in source.read_text(encoding="utf-8").splitlines():
        if "_PERCENT_LITERAL_KEYS" in line and "frozenset" in line:
            table_block = True
        elif table_block and line.startswith("})"):
            break
        elif table_block and ("set_" in line or "_text" in line):
            named += 1
    assert table_block and named == len(_PERCENT_LITERAL_KEYS), \
        f"{named} of {len(_PERCENT_LITERAL_KEYS)} table entries name their writer"
