"""A Retry after a cut download does not refuse for space the .part already holds.

The consent dialog showed the full size; the .part grew on disk since, and the free space read now is smaller by
that much. `download_other` read the full size back from the ask and compared it with the smaller free space, so a
resumable download could be refused as "not enough free disk space". A download module that lists its files reads
its size from the folder, so the check is against what is still to fetch.
"""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf

NAME = "t-models"
SIZE = 1000


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


def _rig(tmp_path, monkeypatch, part_bytes):
    data = b"x" * SIZE
    pinned = mmf.PinnedFile("T/Repo", "0" * 40, "a.gguf", "a.gguf", SIZE, hashlib.sha256(data).hexdigest(), "x")
    models = mmf.MusicModelSet(engine="t", download_name=NAME, purpose="p", consequence="c",
                               licence={"key": "mit", "url": "u", "note": "n"}, files=[pinned], models_subdir=())
    fetched = []
    monkeypatch.setattr(models, "download", lambda report, config=None: fetched.append(True))
    monkeypatch.setitem(mds._OTHER_DOWNLOADS, NAME, models)
    if part_bytes:
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(b"x" * part_bytes)
    svc = mds.ModelDownloadService(llm_manager=None, settings=SimpleNamespace(), local_api=_Api())
    config = {"models_dir": str(tmp_path)}
    monkeypatch.setattr(svc, "_download_config", lambda *a, **k: config)
    # What the owner was shown: the whole file, before any byte was fetched.
    svc._last_required_payload[NAME] = {"size_bytes": SIZE, "installed_bytes": None, "provider_alias": None}
    return svc, fetched


@pytest.mark.parametrize("part_bytes,free,outcome", [
    (900, 150, "success"),    # 100 bytes left (110 with the margin): 150 free is enough, though the file is 1000
    (900, 100, "error"),      # 100 left, the margin needs 110: refused, as before
    (0, 150, "error"),        # no .part: the whole 1000 is to fetch, 150 free is not enough
    (0, 1200, "success"),     # no .part and room for the whole file
])
def test_the_space_needed_is_what_is_still_to_fetch(tmp_path, monkeypatch, part_bytes, free, outcome):
    svc, fetched = _rig(tmp_path, monkeypatch, part_bytes)
    monkeypatch.setattr(mds, "_free_bytes", lambda path: free)

    result = asyncio.run(svc.download_other(NAME))

    assert result["status"] == outcome, result
    assert bool(fetched) == (outcome == "success")
    if outcome == "error":
        assert "not enough free disk space" in result["error"]
