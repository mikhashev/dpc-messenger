"""A failed music engine job names the reason the engine gave, not only "failed".

yue2.cpp answers `GET /job?id=N` with `{"status": "failed", "error": "..."}` since upstream
343c292 (server: report why a job failed, like a prompt too long for the context). DPC took only
`status`, so a person read "yue2.cpp /synth job 3 failed" and the log tail. Card
THE-YUE2-ENGINE-IS-PINNED-TEN-UPSTREAM-COMMITS-BEHIND-AND-CARRIES-AN-UNMERGED-PATCH (Mike, DPC
Project team chat 333).
"""

import asyncio

import pytest

from dpc_client_core.music import engine_base
from dpc_client_core.music.engine_base import SupervisedEngine


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class _Client:
    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        return _Resp(self._payload)


class _Engine(SupervisedEngine):
    base_url = "http://127.0.0.1:1"


def _engine(payload):
    engine = object.__new__(_Engine)
    engine._job_errors = {}
    engine._last_used = 0.0
    engine._client = lambda timeout: _Client(payload)
    engine.tail_log = lambda max_bytes=2000: ""
    return engine


def _status(engine, eid="7"):
    return asyncio.run(engine.job_status(eid))


def test_a_failed_job_carries_the_engines_reason_into_the_failure():
    engine = _engine({"status": "failed", "error": "[Pipeline] prompt 9000 is longer than the context 8192"})
    assert _status(engine) == "failed"
    assert engine.failure("yue2.cpp /synth job 7 failed", "7") == (
        "yue2.cpp /synth job 7 failed: [Pipeline] prompt 9000 is longer than the context 8192")


def test_the_reason_is_taken_once():
    engine = _engine({"status": "failed", "error": "why"})
    _status(engine)
    engine.failure("first", "7")
    assert engine.failure("again", "7") == "again"


def test_an_older_engine_without_an_error_field_reads_as_before():
    engine = _engine({"status": "failed"})
    assert _status(engine) == "failed"
    assert engine.failure("yue2.cpp /synth job 7 failed", "7") == "yue2.cpp /synth job 7 failed"


@pytest.mark.parametrize("error", ["", "   ", None, 42, ["x"]])
def test_an_empty_or_odd_error_is_ignored(error):
    engine = _engine({"status": "failed", "error": error})
    _status(engine)
    assert engine.failure("m", "7") == "m"


def test_an_error_on_a_job_that_did_not_fail_is_not_kept():
    engine = _engine({"status": "done", "error": "stale"})
    assert _status(engine) == "done"
    assert engine.failure("m", "7") == "m"


def test_engine_text_is_one_bounded_line_without_control_characters():
    engine = _engine({"status": "failed", "error": "line one\nline\ttwo\x1b[31m" + "x" * 2000})
    _status(engine)
    out = engine.failure("m", "7")
    assert "\n" not in out and "\t" not in out and "\x1b" not in out
    assert out.startswith("m: line one line two")
    assert len(out) <= len("m: ") + engine_base._MAX_JOB_ERROR_CHARS


def test_reasons_kept_are_bounded_and_belong_to_their_own_job():
    engine = _engine({"status": "failed", "error": "e"})
    for n in range(engine_base._MAX_JOB_ERRORS_KEPT + 10):
        _status(engine, str(n))
    assert len(engine._job_errors) == engine_base._MAX_JOB_ERRORS_KEPT
    assert engine.failure("m", "0") == "m"  # the oldest went first
    last = str(engine_base._MAX_JOB_ERRORS_KEPT + 9)
    assert engine.failure("m", last) == "m: e"


@pytest.mark.asyncio
async def test_a_new_child_starts_with_no_reason_of_the_old_childs_jobs(tmp_path, monkeypatch):
    """Anti's review: yue2.cpp numbers its jobs from 1 in each process, so a reason kept for the
    old child's job 1 must not be read for the new child's job 1."""
    from tests._acestep_helpers import free_env, install_fake_engine, make_engine

    free_env(monkeypatch)
    home = tmp_path / "dpc"
    install_fake_engine(home)
    engine = make_engine(home)
    try:
        await asyncio.wait_for(engine.start(), 30)
        engine._job_errors["1"] = "the old child's reason"
        assert await engine.stop("ui_stop") is True
        await asyncio.wait_for(engine.start(), 30)
        assert engine._job_errors == {}
        assert engine.failure("job 1 failed", "1").startswith("job 1 failed")
        assert "old child" not in engine.failure("job 1 failed", "1")
    finally:
        await engine.stop("ui_stop")
