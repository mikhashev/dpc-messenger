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


def _card(folder, commit_id, parent=""):
    folder.mkdir(parents=True, exist_ok=True)
    named = "" if commit_id == "commit-none" else f"commit_id: {commit_id}\n"
    (folder / f"trees_{commit_id}.md").write_text(
        f"---\n{named}parent_commit: {parent}\n---\n\nwords\n", encoding="utf-8")


FIRST, SECOND, THIRD, GONE = (f"commit-{c * 16}" for c in "123a")


@pytest.mark.asyncio
@pytest.mark.parametrize("cards, history, told", [
    # nothing on this node knows of what stood before the first commit
    ([(FIRST, GONE), (SECOND, FIRST)], [FIRST, SECOND], []),
    # the file of the first commit was lost: the history still begins with it
    ([(SECOND, FIRST), (THIRD, SECOND)], [FIRST, SECOND, THIRD], [SECOND]),
    ([(FIRST, ""), (THIRD, SECOND)], [FIRST, SECOND, THIRD], [THIRD]),
    # with no history there is nothing to call the beginning
    ([(FIRST, GONE)], [], [FIRST]),
    ([("commit-none", GONE)], [], ["commit-none"]),  # a file that names no commit id
])
async def test_only_what_stood_before_the_history_began_is_not_a_warning(home, caplog, cards, history, told):
    for commit_id, parent in cards:
        _card(home / "knowledge", commit_id, parent)
    service = _service({})
    service.pcm_core.load_context().commit_history.extend({"commit_id": c} for c in history)
    with caplog.at_level("INFO", logger="dpc_client_core.service"):
        await CoreService._startup_integrity_check(service)
    warnings = (await CoreService.get_status(service))["integrity_warnings"]
    assert [(w["type"], w["file"]) for w in warnings] == [("missing_parent", f"trees_{c}.md") for c in told]
    assert ("history begins with" in caplog.text) is (not told)


@pytest.mark.asyncio
async def test_a_group_that_never_got_the_commit_before_is_still_told_of(home):
    _card(home / "conversations" / "group-0a52389f2bb6" / "knowledge", FIRST, GONE)
    service = _service({})
    service.pcm_core.load_context().commit_history.append({"commit_id": FIRST})
    await CoreService._startup_integrity_check(service)
    assert [w["type"] for w in (await CoreService.get_status(service))["integrity_warnings"]] == ["missing_parent"]
