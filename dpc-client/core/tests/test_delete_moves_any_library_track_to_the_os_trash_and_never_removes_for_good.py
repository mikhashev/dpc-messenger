"""Delete from the player (Mike, 2026-12-01 and 2026-12-03): every track whose file lies in
the music folder or a watched folder goes, with its sidecars, into the operating system's
trash; the entry and its playlist positions go; a file outside those folders, a volume with no
trash, or a failed move leaves file and entry as they were. The trash call is a stand-in that
moves into a temp folder: no test touches the real trash.
"""

import os
import shutil
import stat

import pytest

from dpc_client_core.local_api import ALLOWED_COMMANDS, is_recorded_command
from dpc_client_core.music import library as library_module
from dpc_client_core.music.library import MusicLibraryError
from tests._music_hide_helpers import folder_with_tracks, generated_dir, library, take
from tests._music_job_commands_helpers import Service, library_tracks, without_tools


@pytest.fixture
def os_trash(tmp_path, monkeypatch):
    """A stand-in for send2trash that moves the file into `<tmp>/os_trash`; the list records calls."""
    bin_dir = tmp_path / "os_trash"
    bin_dir.mkdir()
    calls = []

    def move(path):
        calls.append(os.path.basename(str(path)))
        shutil.move(str(path), str(bin_dir / os.path.basename(str(path))))

    monkeypatch.setattr(library_module, "_send_to_trash", move)
    monkeypatch.setattr(library_module, "_trash_refusal", lambda path: None)
    return calls


@pytest.mark.asyncio
async def test_a_watched_folder_track_goes_to_the_trash_with_its_lrc_and_leaves_the_library(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3", "b.mp3"))
        (music / "a.lrc").write_text("[00:01.00]x")
        (music / "a.json").write_text("{}")  # not DPC's record: a person's own file of that name
        pl = await lib.create_playlist("Mix", [ids["a.mp3"], ids["b.mp3"]])
        flag_before = lib.get_entry(ids["a.mp3"])["deletable"]
        answer = await lib.trash_track(ids["a.mp3"])
        names = [e["source"]["name"] for e in lib.list_entries()]
        playlist = [p for p in lib.list_playlists() if p["id"] == pl["id"]][0]["track_ids"]
    finally:
        await lib.stop()
    assert flag_before is True
    assert not (music / "a.mp3").exists() and not (music / "a.lrc").exists()
    assert (music / "a.json").exists() and (music / "b.mp3").exists()
    assert sorted(os_trash) == ["a.lrc", "a.mp3"] and len(answer["trashed"]) == 2 and answer["kept"] == []
    assert answer["entry_kept"] is False and names == ["b.mp3"] and playlist == [ids["b.mp3"]]
    assert sorted(os.listdir(tmp_path / "os_trash")) == ["a.lrc", "a.mp3"]


@pytest.mark.asyncio
async def test_a_generated_take_goes_to_the_trash_with_its_json_and_lrc_and_other_files_stay(tmp_path, os_trash):
    home = tmp_path / "dpc"
    lib = library(home)
    await lib.open()
    try:
        folder = generated_dir(home)
        wav = take(folder, "take1.wav")
        other = take(folder, "take1.latent.pt")
        (folder / "take1.json").write_text("{}")
        (folder / "take1.lrc").write_text("[00:01.00]x")
        entry = await lib.register_generated(str(wav), job_id="job_1", lineage={"m": 1})
        answer = await lib.trash_track(entry["id"])
        entries = lib.list_entries()
    finally:
        await lib.stop()
    assert sorted(os_trash) == ["take1.json", "take1.lrc", "take1.wav"]
    assert not wav.exists() and other.exists() and entries == [] and len(answer["trashed"]) == 3


@pytest.mark.asyncio
async def test_a_sidecar_another_audio_file_of_the_same_name_still_needs_stays(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("song.mp3", "song.flac"))
        (music / "song.lrc").write_text("[00:01.00]x")
        await lib.trash_track(ids["song.mp3"])
    finally:
        await lib.stop()
    assert os_trash == ["song.mp3"] and (music / "song.lrc").exists() and (music / "song.flac").exists()


@pytest.mark.asyncio
async def test_a_file_outside_the_library_folders_is_refused_and_not_sent_to_the_trash(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        outside = take(tmp_path / "elsewhere", "song.mp3")
        dotdot = os.path.join(str(music), "..", "elsewhere", "song.mp3")
        results = []
        for path in (str(outside), dotdot):
            lib._entries[ids["a.mp3"]]["path"] = path
            flag = lib.get_entry(ids["a.mp3"])["deletable"]
            with pytest.raises(MusicLibraryError) as exc:
                await lib.trash_track(ids["a.mp3"])
            results.append((flag, exc.value.code))
        still = lib.get_entry(ids["a.mp3"])["id"]
    finally:
        await lib.stop()
    assert results == [(False, "outside_library"), (False, "outside_library")]
    assert outside.exists() and os_trash == [] and still == ids["a.mp3"]


@pytest.mark.asyncio
async def test_a_symlink_out_of_the_folder_and_a_non_audio_file_in_the_music_folder_are_refused(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        outside = take(tmp_path / "elsewhere", "song.mp3")
        link = music / "link.mp3"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            link = None
        codes = []
        records = lib.root / "library.json"
        records.parent.mkdir(parents=True, exist_ok=True)
        records.write_text("[]")
        for path in ([str(link)] if link else []) + [str(records)]:
            lib._entries[ids["a.mp3"]]["path"] = path
            with pytest.raises(MusicLibraryError) as exc:
                await lib.trash_track(ids["a.mp3"])
            codes.append(exc.value.code)
    finally:
        await lib.stop()
    assert set(codes) == {"outside_library"} and outside.exists() and records.exists() and os_trash == []


@pytest.mark.asyncio
async def test_with_no_trash_for_the_volume_nothing_is_deleted(tmp_path, os_trash, monkeypatch):
    monkeypatch.setattr(library_module, "_trash_refusal", lambda path: "it is on a network share")
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        with pytest.raises(MusicLibraryError) as exc:
            await lib.trash_track(ids["a.mp3"])
        still = lib.get_entry(ids["a.mp3"])["id"]
    finally:
        await lib.stop()
    assert exc.value.code == "no_trash" and "nothing was deleted" in exc.value.message
    assert (music / "a.mp3").exists() and os_trash == [] and still == ids["a.mp3"]


class TrashPermissionError(PermissionError):
    """Named as send2trash's own, which `_to_trash` recognises by name."""


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, code", [
    (TrashPermissionError("no trash dir on this volume"), "no_trash"),
    (PermissionError("access denied"), "delete_failed"),
    (OSError("the volume went away"), "delete_failed"),
    (ImportError("no send2trash"), "no_trash"),
])
async def test_a_failed_move_to_the_trash_keeps_the_file_and_the_entry(tmp_path, monkeypatch, failure, code):
    def fail(path):
        raise failure
    monkeypatch.setattr(library_module, "_send_to_trash", fail)
    monkeypatch.setattr(library_module, "_trash_refusal", lambda path: None)
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        with pytest.raises(MusicLibraryError) as exc:
            await lib.trash_track(ids["a.mp3"])
        still = lib.get_entry(ids["a.mp3"])["id"]
    finally:
        await lib.stop()
    assert exc.value.code == code and (music / "a.mp3").exists() and still == ids["a.mp3"]


@pytest.mark.asyncio
async def test_a_move_that_reports_success_but_leaves_the_file_is_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(library_module, "_send_to_trash", lambda path: None)
    monkeypatch.setattr(library_module, "_trash_refusal", lambda path: None)
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        with pytest.raises(MusicLibraryError) as exc:
            await lib.trash_track(ids["a.mp3"])
        still = lib.get_entry(ids["a.mp3"])["id"]
    finally:
        await lib.stop()
    assert exc.value.code == "delete_failed" and still == ids["a.mp3"]


@pytest.mark.asyncio
async def test_a_sidecar_the_trash_refuses_stays_and_is_named_while_the_track_goes(tmp_path, monkeypatch):
    moved = []

    def move(path):
        if str(path).endswith(".lrc"):
            raise PermissionError("locked")
        moved.append(os.path.basename(str(path)))
        os.remove(str(path))
    monkeypatch.setattr(library_module, "_send_to_trash", move)
    monkeypatch.setattr(library_module, "_trash_refusal", lambda path: None)
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        (music / "a.lrc").write_text("x")
        answer = await lib.trash_track(ids["a.mp3"])
        entries = lib.list_entries()
    finally:
        await lib.stop()
    assert moved == ["a.mp3"] and len(answer["kept"]) == 1 and answer["kept"][0].endswith("a.lrc")
    assert entries == [] and (music / "a.lrc").exists()


@pytest.mark.asyncio
async def test_a_file_already_gone_or_a_missing_entry_is_refused_by_name(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3", "b.mp3"))
        (music / "a.mp3").unlink()  # gone from disk, the entry not yet marked missing
        with pytest.raises(MusicLibraryError) as vanished:
            await lib.trash_track(ids["a.mp3"])
        lib._entries[ids["b.mp3"]]["missing"] = True
        flag = lib.get_entry(ids["b.mp3"])["deletable"]
        with pytest.raises(MusicLibraryError) as missing:
            await lib.trash_track(ids["b.mp3"])
        with pytest.raises(MusicLibraryError) as unknown:
            await lib.trash_track("trk_ffffffffffffffff")
    finally:
        await lib.stop()
    assert vanished.value.code == "file_missing" and missing.value.code == "file_missing"
    assert flag is False and unknown.value.code == "unknown_track" and os_trash == []


@pytest.mark.asyncio
async def test_a_read_only_file_is_handed_to_the_trash_like_any_other(tmp_path, os_trash):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3",))
        os.chmod(music / "a.mp3", stat.S_IREAD)
        await lib.trash_track(ids["a.mp3"])
    finally:
        await lib.stop()
    assert os_trash == ["a.mp3"]


@pytest.mark.asyncio
async def test_a_track_with_another_copy_of_the_same_audio_stays_on_that_copy(tmp_path, os_trash):
    home = tmp_path / "dpc"
    one, two = tmp_path / "One", tmp_path / "Two"
    for folder in (one, two):
        folder.mkdir()
        (folder / "same.mp3").write_bytes(b"identical audio bytes" * 20)
    lib = library(home)
    await lib.open()
    try:
        for folder in (one, two):
            added = await lib.add_folder(str(folder), scan=False)
            await lib.rescan_folder(added["id"])
            await lib.wait_hashed()
        entries = lib.list_entries()
        assert len(entries) == 1 and entries[0]["alt_paths"]
        first, other = entries[0]["path"], entries[0]["alt_paths"][0]
        answer = await lib.trash_track(entries[0]["id"])
        after = lib.list_entries()
    finally:
        await lib.stop()
    assert answer["entry_kept"] is True and answer["other_copy"] == other
    assert not os.path.exists(first) and os.path.exists(other)
    assert len(after) == 1 and after[0]["path"] == other and not after[0].get("missing")


@pytest.mark.asyncio
async def test_the_delete_command_answers_ok_or_a_named_error_and_is_a_recorded_ui_command(tmp_path, monkeypatch, os_trash):
    without_tools(monkeypatch)
    assert "delete_music_track" in ALLOWED_COMMANDS and is_recorded_command("delete_music_track")
    service = Service(tmp_path / "dpc")
    ids = await library_tracks(service, tmp_path / "Music")
    gone = await service.delete_music_track(track_id="trk_ffffffffffffffff")
    done = await service.delete_music_track(track_id=ids["a.mp3"])
    again = await service.delete_music_track(track_id=ids["a.mp3"])
    await service.stop_music_library()
    assert gone["status"] == "error" and gone["code"] == "unknown_track"
    assert done["status"] == "ok" and done["entry_kept"] is False and done["title"]
    assert again["status"] == "error" and again["code"] == "unknown_track"
    assert not (tmp_path / "Music" / "a.mp3").exists() and (tmp_path / "Music" / "b.mp3").exists()
