"""`get_status` carries the result of the start-up knowledge check.

`integrity_warnings` is broadcast before `start()` binds the local API, so no window was
ever connected to hear it and the banner that shows it never appeared.
"""

from types import SimpleNamespace

import pytest

import dpc_protocol.commit_integrity as ci
import dpc_protocol.crypto as crypto
from dpc_client_core.service import CoreService
from tests.test_the_status_says_whether_the_voice_memory_extra_is_installed import _status_stub


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(crypto, "dpc_home_dir", lambda: tmp_path)
    return tmp_path


def _service(knowledge):
    stub = _status_stub()
    context = SimpleNamespace(knowledge=knowledge, commit_history=[])
    stub.pcm_core = SimpleNamespace(load_context=lambda: context)
    stub.local_api = None
    return stub


@pytest.mark.asyncio
async def test_a_deleted_file_is_named_in_the_status(home):
    service = _service({"trees": SimpleNamespace(markdown_file="knowledge/trees_commit-1.md", commit_id="commit-1")})
    await CoreService._startup_integrity_check(service)
    warnings = (await CoreService.get_status(service))["integrity_warnings"]
    assert [w["topic"] for w in warnings] == ["trees"]
    assert warnings[0]["message"] == 'Topic "trees" references deleted markdown file'


@pytest.mark.asyncio
async def test_a_node_with_nothing_wrong_says_so_with_an_empty_list(home):
    service = _service({})
    await CoreService._startup_integrity_check(service)
    assert (await CoreService.get_status(service))["integrity_warnings"] == []


@pytest.mark.asyncio
async def test_a_status_asked_before_the_check_ended_is_answered(home):
    assert (await CoreService.get_status(_service({})))["integrity_warnings"] == []
