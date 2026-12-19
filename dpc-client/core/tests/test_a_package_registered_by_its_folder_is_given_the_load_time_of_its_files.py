"""The time a run adds for loading a model is the upload time of its package's size. The YuE2 3B package is
registered by its folder, and a folder's own size is 0 on Windows: the margin fell to the base. The size is that of
the files the session loads."""

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import upload_timeout_s
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import (
    STOCK, _engine, _stock_package,
)

MIB = 1024 * 1024


def test_a_folder_package_counts_the_files_the_session_loads(tmp_path):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    main = _stock_package(models_dir)
    main.write_bytes(b"0" * (3 * MIB))
    (models_dir / ac.YUE2_STOCK_VAE).write_bytes(b"0" * MIB)
    (models_dir / main.parent / "a-sidecar-the-session-does-not-name.json").write_bytes(b"0" * (5 * MIB))
    reg = engine.yue2_registration(STOCK)
    assert reg.path.is_dir()
    engine._registered[reg.id] = reg
    assert engine._load_timeout_s(reg.id) == pytest.approx(upload_timeout_s(4 * MIB))
    assert engine._load_timeout_s(reg.id) > upload_timeout_s(0)


def test_a_file_package_counts_its_file_and_a_resident_or_unknown_model_adds_nothing(tmp_path):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    backbone = "rs-ftw-4.6b-v2"
    chosen = ac.YUE2_PRECISIONS[backbone]["q8_0"]
    (models_dir / chosen.package).parent.mkdir(parents=True, exist_ok=True)
    (models_dir / chosen.package).write_bytes(b"0" * (2 * MIB))
    reg = engine.yue2_registration(backbone)
    assert not reg.path.is_dir()
    engine._registered[reg.id] = reg
    assert engine._load_timeout_s(reg.id) == pytest.approx(upload_timeout_s(2 * MIB))
    engine._loaded[reg.id] = "loaded"
    assert engine._load_timeout_s(reg.id) == 0.0
    assert engine._load_timeout_s("not-registered") == 0.0
