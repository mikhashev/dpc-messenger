"""Mike's call, team chat 1036 ("if the files are already there, why breed copies?"): the YuE2 audio tokenizer package
(the head and MERT) is used where yue2.cpp's copies are on disk (`serveurperso/` or `converted/` of `[music]
yue2_models_dir`), not downloaded again and not copied, when they are the pinned files (size and sha256). The folder of
audio.cpp's own wins when it has the file; the registration names whichever file is used by absolute path; the package
counts as present (no download offered) when either copy matches the pin."""

import dataclasses
import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)

FAMILY = ac.YUE2_AUDIO_TOKENIZER_FAMILY
HEAD = ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
HEAD_NAME, MERT_NAME = HEAD.package.name, ac.YUE2_MERT.name
HEAD_BYTES, MERT_BYTES = b"GGUF audio tokenizer head stand-in", b"GGUF MERT stand-in, a little longer"


@pytest.fixture
def pinned(monkeypatch):
    """The two files pinned as the stand-ins' bytes: their size and sha256."""
    models = mmf.for_package(FAMILY)
    monkeypatch.setitem(models.PRECISIONS, ac.YUE2_AUDIO_TOKENIZER_PRECISION, dataclasses.replace(
        models.PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION], sha256=hashlib.sha256(HEAD_BYTES).hexdigest(),
        size=len(HEAD_BYTES)))
    monkeypatch.setitem(models.COMPANIONS, ac.YUE2_MERT.as_posix(), dataclasses.replace(
        models.COMPANIONS[ac.YUE2_MERT.as_posix()], sha256=hashlib.sha256(MERT_BYTES).hexdigest(),
        size=len(MERT_BYTES)))
    return models


def _put(folder: Path, name: str, data: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _rig(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    return home, engine, home / "models" / "music" / "yue2", ac.default_models_dir(home)


def _config(home):
    settings = SimpleNamespace(dpc_home_dir=home, get=lambda s, k, f=None: f)
    return mmf.AUDIOCPP_YUE2_AUDIO_TOKENIZER_MODELS.download_config(settings)


def _both_in(folder: Path):
    return _put(folder, HEAD_NAME, HEAD_BYTES), _put(folder, MERT_NAME, MERT_BYTES)


@pytest.mark.parametrize("sub", ["serveurperso", "converted"])
def test_copies_only_in_yue2_cpps_folder_are_used_where_they_are_with_no_download_offered(tmp_path, pinned, sub):
    home, engine, yue2, own = _rig(tmp_path)
    head, mert = _both_in(yue2 / sub)
    assert engine.package_path(HEAD.package) == head and engine.package_path(ac.YUE2_MERT) == mert
    assert engine.audio_tokenizer_problem() is None and engine.package_pin_problem(FAMILY, HEAD) is None
    assert engine.package_install_info(FAMILY)["model_files_present"] is True
    row = next(p for p in engine.packages() if p["family"] == FAMILY)
    assert row["present"] is True and row["missing_files"] == []
    # the fetcher agrees, so the Create panel's Download and the consent dialog have nothing to ask
    assert pinned.missing(_config(home)) == [] and pinned.is_present(_config(home)) and pinned.size_bytes(_config(home)) == 0
    # the registration names those files by absolute path, and nothing was copied into audio.cpp's folder
    options = dict(engine.yue2_registration("rs-ftw-4.6b-v2", audio_tokenizer=True).session_options)
    assert Path(options[ac.YUE2_AUDIO_TOKENIZER_OPTION]) == head and Path(options[ac.YUE2_MERT_OPTION]) == mert
    assert not (own / HEAD.package).exists() and not (own / ac.YUE2_MERT).exists()


def test_each_file_is_found_on_its_own_and_serveurperso_comes_before_converted(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    head = _put(yue2 / "converted", HEAD_NAME, HEAD_BYTES)
    mert = _put(yue2 / "serveurperso", MERT_NAME, MERT_BYTES)            # one in each folder
    assert engine.package_path(HEAD.package) == head and engine.package_path(ac.YUE2_MERT) == mert
    assert engine.audio_tokenizer_problem() is None and pinned.missing(_config(home)) == []
    both = _put(yue2 / "serveurperso", HEAD_NAME, HEAD_BYTES)             # now in both: the same one every time
    assert engine.package_path(HEAD.package) == both == engine.package_path(HEAD.package)


def test_a_file_in_audio_cpps_own_folder_wins_over_yue2_cpps(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    _both_in(yue2 / "serveurperso")
    mine = _put(own / HEAD.package.parent, HEAD_NAME, HEAD_BYTES)
    assert engine.package_path(HEAD.package) == mine
    assert engine.package_path(ac.YUE2_MERT) == yue2 / "serveurperso" / MERT_NAME      # the other file, not there: yue2's
    assert engine.audio_tokenizer_problem() is None


def test_neither_copy_there_offers_the_download_of_both_files(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    assert engine.package_path(HEAD.package) == own / HEAD.package
    assert engine.audio_tokenizer_problem() and engine.package_install_info(FAMILY)["model_files_present"] is False
    assert [f.name for f in pinned.missing(_config(home))] == [HEAD_NAME, MERT_NAME]
    row = next(p for p in engine.packages() if p["family"] == FAMILY)
    assert row["present"] is False and [m["name"] for m in row["missing_files"]] == [HEAD_NAME, MERT_NAME]


def test_a_same_size_file_with_other_contents_in_yue2_cpps_folder_is_not_used(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    _put(yue2 / "serveurperso", HEAD_NAME, bytes(len(HEAD_BYTES)))               # the right size, other bytes
    _put(yue2 / "serveurperso", MERT_NAME, bytes(len(MERT_BYTES)))
    assert engine.package_path(HEAD.package) == own / HEAD.package               # not taken
    assert engine.audio_tokenizer_problem() is not None
    assert [f.name for f in pinned.missing(_config(home))] == [HEAD_NAME, MERT_NAME]
    # the neighbours: another size is not it either, and a good copy in the second folder is used past the bad first
    _put(yue2 / "serveurperso", HEAD_NAME, HEAD_BYTES + b"!")
    assert engine.package_path(HEAD.package) == own / HEAD.package
    good = _put(yue2 / "converted", HEAD_NAME, HEAD_BYTES)
    assert engine.package_path(HEAD.package) == good
    assert [f.name for f in pinned.missing(_config(home))] == [MERT_NAME]


def test_a_custom_yue2_models_folder_is_the_one_looked_in(tmp_path, pinned):
    home = tmp_path / "dpc"
    install_binary(home)
    elsewhere = tmp_path / "big disk" / "yue2"
    engine = make_engine(home, {"yue2_models_dir": str(elsewhere)})
    _both_in(elsewhere / "serveurperso")
    assert engine.package_path(HEAD.package) == elsewhere / "serveurperso" / HEAD_NAME
    assert engine.audio_tokenizer_problem() is None
    # with no such setting the default folder is looked in, and a copy only in the custom one is not found
    default_engine = make_engine(home)
    assert default_engine.package_path(HEAD.package) == ac.default_models_dir(home) / HEAD.package


def test_the_resolver_hashes_a_file_once_per_size_and_mtime(tmp_path, pinned, monkeypatch):
    home, engine, yue2, own = _rig(tmp_path)
    _both_in(yue2 / "serveurperso")
    opened = []
    real = open

    def counting(path, *a, **kw):
        if str(path).endswith(HEAD_NAME) and "b" in (a[0] if a else kw.get("mode", "")):
            opened.append(str(path))
        return real(path, *a, **kw)
    monkeypatch.setattr(mmf, "open", counting, raising=False)
    for _ in range(3):
        engine.package_path(HEAD.package)
    assert len(opened) == 1


# -- Anti's and Zcode's review of 7003562a: the packages table, the fetcher and the registration agree ---------------


def _row(engine):
    return next(p for p in engine.packages() if p["family"] == FAMILY)


@pytest.mark.parametrize("cut", [HEAD_BYTES[:-3], b""])       # a partial file, an empty one
def test_a_cut_file_in_audio_cpps_folder_does_not_hide_a_good_copy_and_the_table_agrees(tmp_path, pinned, cut):
    home, engine, yue2, own = _rig(tmp_path)
    head, mert = _both_in(yue2 / "serveurperso")
    _put(own / HEAD.package.parent, HEAD_NAME, cut)
    assert engine.package_path(HEAD.package) == head and engine.package_path(ac.YUE2_MERT) == mert
    row = _row(engine)
    assert row["present"] is True and row["missing_files"] == [] and pinned.missing(_config(home)) == []
    assert engine.package_install_info(FAMILY)["model_files_present"] is True


def test_a_cut_file_with_no_copy_is_offered_for_download_and_the_table_agrees(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    mine = _put(own / HEAD.package.parent, HEAD_NAME, HEAD_BYTES[:-3])
    _put(yue2 / "serveurperso", MERT_NAME, MERT_BYTES)
    assert engine.package_path(HEAD.package) == mine
    row = _row(engine)
    assert row["present"] is False and [m["name"] for m in row["missing_files"]] == [HEAD_NAME]
    assert [f.name for f in pinned.missing(_config(home))] == [HEAD_NAME]
    # the neighbour: the own file of the pinned size, other bytes, still wins (`package_pin_problem` names it)
    _put(own / HEAD.package.parent, HEAD_NAME, bytes(len(HEAD_BYTES)))
    _put(yue2 / "serveurperso", HEAD_NAME, HEAD_BYTES)
    assert engine.package_path(HEAD.package) == own / HEAD.package
    assert engine.package_pin_problem(FAMILY, HEAD) is not None


@pytest.mark.parametrize("relative", [True, False])
def test_a_relative_yue2_models_folder_is_made_absolute_and_its_copies_are_hashed(tmp_path, pinned, monkeypatch,
                                                                                  relative):
    home = tmp_path / "dpc"
    install_binary(home)
    monkeypatch.chdir(tmp_path)
    where = tmp_path / "rel" / "yue2"
    engine = make_engine(home, {"yue2_models_dir": "rel/yue2" if relative else str(where)})
    head, mert = _both_in(where / "serveurperso")
    path = engine.package_path(HEAD.package)
    assert path.is_absolute() and path == head
    options = dict(engine.yue2_registration("rs-ftw-4.6b-v2", audio_tokenizer=True).session_options)
    assert Path(options[ac.YUE2_AUDIO_TOKENIZER_OPTION]).is_absolute()
    assert Path(options[ac.YUE2_MERT_OPTION]) == mert
    # a same-size copy with other bytes under the relative folder is not counted present by the fetcher
    config = {**_config(home), "yue2_models_dir": "rel/yue2" if relative else str(where)}
    assert pinned.missing(config) == []
    bad = _put(where / "serveurperso", HEAD_NAME, bytes(len(HEAD_BYTES)))
    # Windows mtime ticks (~15.6 ms): advance mtime_ns so _matches_pin sees the overwrite rather than the cache.
    st = bad.stat()
    os.utime(bad, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert [f.name for f in pinned.missing(config)] == [HEAD_NAME]
    # Sibling: a different-size overwrite invalidates the cache even with identical mtime_ns.
    good = _put(where / "serveurperso", HEAD_NAME, HEAD_BYTES)
    st = good.stat()
    good_mtime = st.st_mtime_ns + 10_000_000_000
    os.utime(good, ns=(st.st_atime_ns, good_mtime))
    assert pinned.missing(config) == []
    diff = _put(where / "serveurperso", HEAD_NAME, bytes(len(HEAD_BYTES) + 7))
    os.utime(diff, ns=(st.st_atime_ns, good_mtime))
    assert [f.name for f in pinned.missing(config)] == [HEAD_NAME]


def test_a_relative_audio_cpp_models_folder_is_named_absolute_to_the_server(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    monkeypatch.chdir(tmp_path)
    engine = make_engine(home, {"audiocpp_models_dir": "models-here"})
    assert engine.package_path(ac.ROSVOT_PACKAGE) == tmp_path / "models-here" / ac.ROSVOT_PACKAGE
    assert make_engine(home).package_path(ac.ROSVOT_PACKAGE) == ac.default_models_dir(home) / ac.ROSVOT_PACKAGE


def test_yue2_cpps_folder_itself_is_looked_in_last(tmp_path, pinned):
    home, engine, yue2, own = _rig(tmp_path)
    root_head, root_mert = _both_in(yue2)
    assert engine.package_path(HEAD.package) == root_head and engine.package_path(ac.YUE2_MERT) == root_mert
    assert _row(engine)["missing_files"] == [] and pinned.missing(_config(home)) == []
    converted = _put(yue2 / "converted", HEAD_NAME, HEAD_BYTES)           # a subfolder's copy comes first
    assert engine.package_path(HEAD.package) == converted


def test_a_running_server_and_the_table_read_the_same_yue2_folder_after_it_changed(tmp_path, pinned):
    home = tmp_path / "dpc"
    install_binary(home)
    first, second = tmp_path / "first", tmp_path / "second"
    values = {"audiocpp_port": "0", "yue2_models_dir": str(first)}

    def config():
        return ac.read_config(lambda s, k, f=None: values.get(k, f), home)
    engine = make_engine(home, values)
    engine._config_source = config
    _both_in(second / "serveurperso")
    engine.alive = lambda: True                    # a running server keeps `self.config`; the table reads the settings
    values["yue2_models_dir"] = str(second)
    assert engine.config.yue2_models_dir == first                          # the server's own config is the old one
    row = _row(engine)
    assert row["present"] is True and row["missing_files"] == []
    assert engine.package_install_info(FAMILY)["model_files_present"] is True
    # and back: the copy is not in the folder the settings name now
    values["yue2_models_dir"] = str(first)
    row = _row(engine)
    assert row["present"] is False and [m["name"] for m in row["missing_files"]] == [HEAD_NAME, MERT_NAME]


def test_a_files_verdict_is_kept_per_pin(tmp_path, pinned):
    path = _put(tmp_path, HEAD_NAME, HEAD_BYTES)
    pin = pinned.PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
    other = dataclasses.replace(pin, sha256="0" * 64)
    assert mmf._matches_pin(path, other) is False
    assert mmf._matches_pin(path, pin) is True          # the first verdict is not read for another pin
    assert mmf._matches_pin(path, other) is False
