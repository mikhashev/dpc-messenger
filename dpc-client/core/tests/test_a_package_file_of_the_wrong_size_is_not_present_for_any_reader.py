"""The packages table and the download's `missing_files` read one test: a file is in place when it has the size DPC
pins for it. A truncated file used to be `present: True` in the table while Download listed it as missing.
Routing keeps asking whether the files are there (`package_present`); the job then names the differing file
(`package_pin_problem`) instead of saying the package is not downloaded."""

import pytest

from dpc_client_core.music import audiocpp as ac
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import (
    STOCK, _engine, _stock_package,
)


def _row(engine, name):
    return next(p for p in engine.packages() if p["name"] == name)


@pytest.mark.parametrize("which", ["main", "companion"])
def test_a_truncated_file_makes_the_package_absent_everywhere_at_once(tmp_path, monkeypatch, which):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    main = _stock_package(models_dir, monkeypatch)
    chosen = ac.YUE2_PRECISIONS[STOCK]["q8_0"]
    assert engine.package_present(chosen) and engine.yue2_problem(STOCK) is None
    row = _row(engine, ac.package_name("yue2", STOCK))
    assert row["present"] is True and row["missing_files"] == []

    victim = main if which == "main" else models_dir / ac.YUE2_STOCK_VAE
    victim.write_bytes(victim.read_bytes()[:-3])

    assert engine.package_present(chosen) and not engine.package_complete(chosen)
    assert "differs from the one DPC pins" in engine.package_pin_problem("yue2", chosen, STOCK)
    assert engine.package_install_info("yue2", STOCK)["model_files_present"] is False
    row = _row(engine, ac.package_name("yue2", STOCK))
    assert row["present"] is False
    assert [f["name"] for f in row["missing_files"]] == [victim.name]


def test_a_file_package_of_another_family_follows_the_same_test(tmp_path, monkeypatch):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
        pin_stand_in,
    )
    chosen = ac.ACE_MUSIC_PRECISIONS["q8_0"]
    path = models_dir / chosen.package
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF ace stand-in")
    pin_stand_in(monkeypatch, path, "ace_music", "q8_0")
    assert engine.package_complete(chosen)
    path.write_bytes(b"GGUF ace")
    assert not engine.package_complete(chosen)
    path.unlink()
    assert not engine.package_complete(chosen) and not engine.package_present(chosen)
