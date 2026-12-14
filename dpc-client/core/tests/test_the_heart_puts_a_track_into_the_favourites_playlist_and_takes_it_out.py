"""The heart (Mike, 2026-11-27): one click puts the current track into a playlist called
Favourites, another takes it out. The playlist is an ordinary user playlist with a fixed id,
made by the first heart, and it is not Keep (which decides a take)."""

import pytest

from dpc_client_core.local_api import ALLOWED_COMMANDS, is_recorded_command
from dpc_client_core.music.library import FAVOURITES_ID, MusicLibraryError
from tests._music_hide_helpers import folder_with_tracks, generated_dir, library, take
from tests._music_job_commands_helpers import Service, library_tracks, without_tools


def _favourites(lib):
    return [p for p in lib.list_playlists() if p["id"] == FAVOURITES_ID]


@pytest.mark.asyncio
async def test_the_first_heart_makes_the_playlist_and_a_second_one_adds_no_duplicate(tmp_path):
    lib = library(tmp_path / "dpc")
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, tmp_path / "Music", ("a.mp3", "b.mp3"))
        before = _favourites(lib)
        first = await lib.set_favourite(ids["a.mp3"], True)
        again = await lib.set_favourite(ids["a.mp3"], True)
        second = await lib.set_favourite(ids["b.mp3"], True)
        playlist = _favourites(lib)[0]
    finally:
        await lib.stop()
    assert before == []
    assert first["favourite"] is True and first["playlist"]["name"] == "Favourites" and first["playlist"]["kind"] == "user"
    assert again["favourite"] is True and again["playlist"]["track_ids"] == [ids["a.mp3"]]
    assert second["playlist"]["track_ids"] == [ids["a.mp3"], ids["b.mp3"]]
    assert playlist["track_ids"] == [ids["a.mp3"], ids["b.mp3"]] and playlist["id"] == FAVOURITES_ID


@pytest.mark.asyncio
async def test_a_second_click_takes_the_track_out_and_leaves_the_others_in_order(tmp_path):
    lib = library(tmp_path / "dpc")
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, tmp_path / "Music", ("a.mp3", "b.mp3", "c.mp3"))
        for name in ("a.mp3", "b.mp3", "c.mp3"):
            await lib.set_favourite(ids[name], True)
        out = await lib.set_favourite(ids["b.mp3"], False)
        out_again = await lib.set_favourite(ids["b.mp3"], False)  # not in it: no error
        remaining = _favourites(lib)[0]["track_ids"]
        library_has_all = len(lib.list_entries()) == 3  # the heart never touches the library
    finally:
        await lib.stop()
    assert out["favourite"] is False and out_again["favourite"] is False
    assert remaining == [ids["a.mp3"], ids["c.mp3"]] and library_has_all


@pytest.mark.asyncio
async def test_taking_out_with_no_playlist_makes_none(tmp_path):
    lib = library(tmp_path / "dpc")
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, tmp_path / "Music", ("a.mp3",))
        answer = await lib.set_favourite(ids["a.mp3"], False)
        exists = _favourites(lib)
    finally:
        await lib.stop()
    assert answer == {"track_id": ids["a.mp3"], "favourite": False, "playlist": None}
    assert exists == []


@pytest.mark.asyncio
async def test_a_hidden_track_and_a_generated_take_can_be_hearted_and_an_unknown_one_cannot(tmp_path):
    home = tmp_path / "dpc"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, tmp_path / "Music", ("a.mp3",))
        await lib.set_hidden(ids["a.mp3"], True)
        wav = take(generated_dir(home), "take1.wav")
        entry = await lib.register_generated(str(wav), job_id="job_1", lineage={})
        hidden = await lib.set_favourite(ids["a.mp3"], True)
        generated = await lib.set_favourite(entry["id"], True)
        with pytest.raises(MusicLibraryError) as unknown:
            await lib.set_favourite("trk_ffffffffffffffff", True)
        hidden_flag = lib.get_entry(ids["a.mp3"]).get("hidden")
    finally:
        await lib.stop()
    assert hidden["favourite"] is True and generated["playlist"]["track_ids"] == [ids["a.mp3"], entry["id"]]
    assert unknown.value.code == "unknown_track" and hidden_flag is True


@pytest.mark.asyncio
async def test_a_renamed_favourites_stays_the_heart_list_and_a_deleted_one_is_made_again(tmp_path):
    lib = library(tmp_path / "dpc")
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, tmp_path / "Music", ("a.mp3", "b.mp3"))
        await lib.set_favourite(ids["a.mp3"], True)
        await lib.update_playlist(FAVOURITES_ID, name="Loved")
        await lib.set_favourite(ids["b.mp3"], True)
        renamed = _favourites(lib)[0]
        await lib.delete_playlist(FAVOURITES_ID)
        gone = _favourites(lib)
        remade = await lib.set_favourite(ids["b.mp3"], True)
    finally:
        await lib.stop()
    assert renamed["name"] == "Loved" and renamed["track_ids"] == [ids["a.mp3"], ids["b.mp3"]]
    assert gone == [] and remade["playlist"]["name"] == "Favourites" and remade["playlist"]["track_ids"] == [ids["b.mp3"]]


@pytest.mark.asyncio
async def test_a_hearted_track_survives_a_reload_and_leaves_with_a_removed_missing_entry(tmp_path):
    home, music = tmp_path / "dpc", tmp_path / "Music"
    lib = library(home)
    await lib.open()
    try:
        _, ids = await folder_with_tracks(lib, music, ("a.mp3", "b.mp3"))
        await lib.set_favourite(ids["a.mp3"], True)
        await lib.set_favourite(ids["b.mp3"], True)
    finally:
        await lib.stop()
    again = library(home)
    await again.open()
    try:
        reloaded = _favourites(again)[0]["track_ids"]
        again._entries[ids["b.mp3"]]["missing"] = True
        await again.remove_missing(ids["b.mp3"])
        after = _favourites(again)[0]["track_ids"]
    finally:
        await again.stop()
    assert reloaded == [ids["a.mp3"], ids["b.mp3"]] and after == [ids["a.mp3"]]


@pytest.mark.asyncio
async def test_the_heart_command_defaults_to_on_refuses_a_non_boolean_and_is_a_recorded_ui_command(tmp_path, monkeypatch):
    without_tools(monkeypatch)
    assert "set_music_favourite" in ALLOWED_COMMANDS and is_recorded_command("set_music_favourite")
    service = Service(tmp_path / "dpc")
    ids = await library_tracks(service, tmp_path / "Music")
    default_on = await service.set_music_favourite(track_id=ids["a.mp3"])
    off = await service.set_music_favourite(track_id=ids["a.mp3"], favourite=False)
    for bad in ("false", 0, "yes"):
        refused = await service.set_music_favourite(track_id=ids["a.mp3"], favourite=bad)
        assert refused["status"] == "error" and refused["code"] == "invalid_params", bad
    unknown = await service.set_music_favourite(track_id="trk_ffffffffffffffff", favourite=True)
    listed = await service.list_music_playlists()
    await service.stop_music_library()
    assert default_on["status"] == "ok" and default_on["favourite"] is True
    assert off["favourite"] is False and off["playlist"]["track_ids"] == []
    assert unknown["status"] == "error" and unknown["code"] == "unknown_track"
    assert [p["id"] for p in listed["playlists"]].count(FAVOURITES_ID) == 1
