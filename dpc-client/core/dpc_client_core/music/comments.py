"""Timecoded listening notes on a library track: `mp.comment/1` (SPEC §4), stored per track.

```
<DPC home>/music/comments/<track id>.json     [mp.comment/1], oldest first
```

The key is the library entry id (`trk_` + 16 hex). It persists across a rescan and a
relink (the known entry takes the new path), so the comments follow the track; when the
library folds one entry into another (a duplicate, a missing twin) it calls `merge`, which
moves the comments to the surviving entry. Each file is one JSON array replaced whole in
one step (`store.atomic_write_json`), read with `store.load_records` so a file that does
not parse is moved aside and a record that fails its schema is kept aside, never lost.

**When an entry is removed** (`remove_missing_music_tracks`, a folder removal, deleting a
generated file) its comments file is **kept** on disk when it holds comments: it is a few KB
of the person's own words. `sweep_orphans` (run once, on the first comments call after the library's
initial scan has completed) removes only the files of an id the library no longer knows that hold no
comment (`[]`): what a merge or the deletion of a track's last comment leaves. Before that scan an id
missing from memory may be a live track not scanned yet, so the sweep waits for
`MusicLibrary.initial_scan_done` (Zcode #193) and a call before it leaves every file alone. The flag is
raised only by a pass in which every watched folder was read to the end (follow-up 19, Zcode #199): a
folder that is unreadable, partly read, over the folder limit or whose scan raised holds it down, so
the sweep waits for a later clean pass and the empty file of a live track in such a folder stays.

**A merge past the cap** (follow-up 16, Zcode #188 finding 9): the moved comments are attached
to the surviving track even when that takes it over `MAX_COMMENTS_PER_TRACK`; the cap only
refuses an add. The earlier way, writing the surplus back to the folded entry's file, left
comments under an id the library had deleted (`unknown_track` for good, nobody to clean the
file). An over-cap track lists all its comments and refuses adds until some are deleted.

The core reads and writes the fields SPEC §4 names. `action` is `note` or one of the built
region edits (`regenerate_region`, `fix_seam`, `remove_region`, `region_edit.py`), which need a
region; `extend_ending` is refused as `action_unsupported` (the capabilities report's "planned").
`version_id` is the constant `ORIGINAL_VERSION_ID` because the core has no versions yet: an edit's
takes are sibling files with their own library entries, the base is never changed. `author` is the
local person, `{kind: "human", name: "Me"}` (the prototype's own value), or the agent that proposed
an edit (`add(..., author=)`).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import schemas
from .library import MusicLibrary, MusicLibraryError
from .region_edit import BUILT_ACTIONS
from .store import atomic_write_json, load_records, music_dir_of

logger = logging.getLogger(__name__)

COMMENTS_DIR = "comments"
MAX_TEXT_CHARS = 2000
# The most comments one track holds. The `add_music_comment` command is reachable by an agent, and
# every add rewrites the whole file, so the count is bounded (error `too_many_comments`).
MAX_COMMENTS_PER_TRACK = 500
# SPEC §4 requires a version id; versions do not exist in the core yet, so every comment is
# on "the original": `ver_` + 16 zeros.
ORIGINAL_VERSION_ID = "ver_" + "0" * 16
LOCAL_AUTHOR = {"kind": "human", "name": "Me"}
SUPPORTED_ACTIONS = ("note", *BUILT_ACTIONS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        raise MusicLibraryError("invalid_comment", f"{field} must be a number")
    return float(value)


def check_action(action: Any) -> str:
    if action is None:
        return "note"
    if action not in schemas.COMMENT_ACTIONS:
        raise MusicLibraryError("invalid_comment", f"action {action!r} is not one of {schemas.COMMENT_ACTIONS}")
    if action not in SUPPORTED_ACTIONS:
        raise MusicLibraryError(
            "action_unsupported", f"the action {action!r} is planned and not supported yet; these work now: "
                                  f"{', '.join(SUPPORTED_ACTIONS)}")
    return action


def check_action_range(action: str, t_end: Optional[float]) -> None:
    """A region edit needs a region: a point comment carries only a note."""
    if action in BUILT_ACTIONS and t_end is None:
        raise MusicLibraryError("invalid_comment", f"the {action} action needs a region (an end time)")


def check_author(author: Any) -> dict:
    if author is None:
        return dict(LOCAL_AUTHOR)
    if (not isinstance(author, dict) or set(author) != {"kind", "name"} or author["kind"] not in ("human", "agent")
            or not isinstance(author["name"], str) or not author["name"].strip()):
        raise MusicLibraryError("invalid_comment", "author must be {kind: human|agent, name}")
    return {"kind": author["kind"], "name": author["name"].strip()[:80]}


def check_text(text: Any) -> str:
    if not isinstance(text, str) or not text.strip():
        raise MusicLibraryError("invalid_comment", "text is required")
    text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise MusicLibraryError("invalid_comment", f"text is {len(text)} characters; the limit is {MAX_TEXT_CHARS}")
    return text


# How far past the end a time may be and still mean the end: the UI shows two decimals and reads
# the duration from the audio element, which can differ from the library's by a few ms.
EDGE_SLACK_S = 0.05


def _at_most_the_end(t: float, duration_s: Optional[float]) -> float:
    return duration_s if duration_s is not None and duration_s < t <= duration_s + EDGE_SLACK_S else t


def check_range(start_s: Any, end_s: Any, duration_s: Optional[float]) -> tuple:
    """`(t_start, t_end)`: `t_start` >= 0 and within the duration when it is known, `t_end`
    null for a point, else greater than `t_start` and within the duration. A time past the end
    by no more than `EDGE_SLACK_S` is the end."""
    start = _at_most_the_end(_number(start_s, "start_s"), duration_s)
    if start < 0:
        raise MusicLibraryError("invalid_comment", "start_s must be >= 0")
    if duration_s is not None and start > duration_s:
        raise MusicLibraryError("invalid_comment", f"start_s {start:g} is past the end of the track ({duration_s:g} s)")
    if end_s is None:
        return start, None
    end = _at_most_the_end(_number(end_s, "end_s"), duration_s)
    if end <= start:
        raise MusicLibraryError("invalid_comment", "end_s must be greater than start_s (leave it empty for a point)")
    if duration_s is not None and end > duration_s:
        raise MusicLibraryError("invalid_comment", f"end_s {end:g} is past the end of the track ({duration_s:g} s)")
    return start, end


def _sort_key(c: dict) -> tuple:
    return (c["t_start"], c["created_at"], c["id"])


class MusicComments:
    def __init__(self, dpc_home_dir: Path, library: MusicLibrary):
        self.library = library
        self.root = music_dir_of(dpc_home_dir) / COMMENTS_DIR
        # Orders the coroutines of one loop. It cannot guard `merge`, which the library calls
        # synchronously (from the loop or a worker thread), so every read-modify-write of a comments
        # file also runs under `_file_lock`, a thread lock `merge` takes too.
        self._lock = asyncio.Lock()
        self._file_lock = threading.RLock()
        self._swept = False

    def comments_path(self, track_id: str) -> Path:
        if not isinstance(track_id, str) or not schemas.TRACK_ID_RE.match(track_id):
            raise MusicLibraryError("invalid_track_id", f"not a track id: {track_id!r}")
        return self.root / f"{track_id}.json"

    def _read(self, track_id: str) -> List[dict]:
        return load_records(self.comments_path(track_id), schemas.validate_comment)

    def _write(self, track_id: str, comments: List[dict]) -> None:
        atomic_write_json(self.comments_path(track_id), comments)

    def _duration(self, track_id: str) -> Optional[float]:
        """The entry's duration when known; refuses an id the library does not hold."""
        d = self.library.get_entry(track_id).get("duration_s")
        return float(d) if isinstance(d, (int, float)) and not isinstance(d, bool) and d > 0 else None

    def _sweep_once(self) -> None:
        """`sweep_orphans` on the first call after the library's initial scan has completed (a call
        before it sweeps nothing and leaves the sweep to a later call); a failure is logged, never
        raised."""
        with self._file_lock:
            if self._swept or not getattr(self.library, "initial_scan_done", False):
                return
            self._swept = True
        try:
            removed = self.sweep_orphans()
            if removed:
                logger.info("music: removed %d empty comments file(s) of removed tracks", removed)
        except Exception:
            logger.warning("music: the orphan comments sweep failed", exc_info=True)

    async def list(self, track_id: str) -> List[dict]:
        self._duration(track_id)
        await asyncio.to_thread(self._sweep_once)
        comments = await asyncio.to_thread(self._read, track_id)
        return sorted(copy.deepcopy(comments), key=_sort_key)

    async def add(self, track_id: str, start_s: Any, end_s: Any = None, text: Any = None,
                  action: Any = None, *, author: Any = None) -> dict:
        duration = self._duration(track_id)
        t_start, t_end = check_range(start_s, end_s, duration)
        body = check_text(text)
        act = check_action(action)
        check_action_range(act, t_end)
        who = check_author(author)
        now = _now()
        comment = {
            "schema": schemas.COMMENT,
            "id": f"cmt_{secrets.token_hex(8)}",
            "track_id": track_id,
            "version_id": ORIGINAL_VERSION_ID,
            "kind": "point" if t_end is None else "region",
            "t_start": t_start,
            "t_end": t_end,
            "text": body,
            "action": act,
            "author": who,
            "created_at": now,
            "updated_at": now,
        }
        schemas.validate_comment(comment)
        def append() -> None:
            with self._file_lock:
                self._duration(track_id)   # still in the library: a merge may have folded it away
                comments = self._read(track_id)
                if len(comments) >= MAX_COMMENTS_PER_TRACK:
                    raise MusicLibraryError(
                        "too_many_comments", f"this track already has {len(comments)} comments; the limit is "
                                             f"{MAX_COMMENTS_PER_TRACK}. Delete some before adding more")
                comments.append(comment)
                self._write(track_id, comments)
        async with self._lock:
            await asyncio.to_thread(append)
        return copy.deepcopy(comment)

    async def update(self, track_id: str, comment_id: Any, **fields: Any) -> dict:
        """Change `start_s`, `end_s`, `text` and/or `action` of one comment; a field that is
        not passed stays. `end_s=None` passed explicitly makes the comment a point."""
        def change() -> dict:
            with self._file_lock:
                duration = self._duration(track_id)   # still in the library: a merge may have folded it away
                comments = self._read(track_id)
                comment = next((c for c in comments if c["id"] == comment_id), None)
                if comment is None:
                    raise MusicLibraryError("unknown_comment", f"no comment {comment_id!r} on {track_id}")
                start = fields["start_s"] if "start_s" in fields else comment["t_start"]
                end = fields["end_s"] if "end_s" in fields else comment["t_end"]
                t_start, t_end = check_range(start, end, duration)
                updated = dict(comment)
                updated.update(t_start=t_start, t_end=t_end, kind="point" if t_end is None else "region")
                if "text" in fields:
                    updated["text"] = check_text(fields["text"])
                if "action" in fields:
                    updated["action"] = check_action(fields["action"])
                check_action_range(updated["action"], t_end)
                updated["updated_at"] = _now()
                schemas.validate_comment(updated)
                comments[comments.index(comment)] = updated
                self._write(track_id, comments)
                return updated
        async with self._lock:
            updated = await asyncio.to_thread(change)
        return copy.deepcopy(updated)

    async def delete(self, track_id: str, comment_id: Any) -> None:
        self._duration(track_id)

        def remove() -> None:
            with self._file_lock:
                self._duration(track_id)
                comments = self._read(track_id)
                kept = [c for c in comments if c["id"] != comment_id]
                if len(kept) == len(comments):
                    raise MusicLibraryError("unknown_comment", f"no comment {comment_id!r} on {track_id}")
                self._write(track_id, kept)
        async with self._lock:
            await asyncio.to_thread(remove)

    def merge(self, from_id: str, to_id: str) -> None:
        """The library folded entry `from_id` into `to_id`: its comments move to `to_id`
        (re-keyed) and its file goes. Synchronous: the library calls it from `_delete_entry`,
        on the loop or in a worker thread, so it cannot wait on the asyncio lock; it takes the
        thread lock every comment write holds, so an add that is writing `from_id` finishes
        first and its comment moves with the rest. Every moved comment is attached to `to_id`,
        also past `MAX_COMMENTS_PER_TRACK` (the cap refuses adds, it never loses a comment); the
        file of `from_id` then goes."""
        if from_id == to_id:
            return
        src = self.comments_path(from_id)
        with self._file_lock:
            if not src.exists():
                return
            moved = self._read(from_id)
            if moved:
                existing = self._read(to_id)
                have = {c["id"] for c in existing}
                fresh = [c for c in moved if c["id"] not in have]
                existing.extend({**c, "track_id": to_id} for c in fresh)
                self._write(to_id, existing)
                if len(existing) > MAX_COMMENTS_PER_TRACK:
                    logger.warning("music: %s has %d comments (over the %d cap) after folding %s into it; "
                                   "adds are refused until some are deleted", to_id, len(existing),
                                   MAX_COMMENTS_PER_TRACK, from_id)
            try:
                src.unlink()
            except OSError:
                logger.warning("music: could not remove %s after moving its comments to %s", src.name, to_id)

    def sweep_orphans(self) -> int:
        """Remove the comments files of an id the library no longer knows that hold no comment
        (an empty JSON array). A file with comments, one that does not parse and a name that is
        not a track id are never touched. Returns how many files went. Synchronous, thread-safe."""
        removed = 0
        with self._file_lock:
            try:
                files = sorted(self.root.glob("*.json"))
            except OSError:
                return 0
            for path in files:
                track_id = path.stem
                if not schemas.TRACK_ID_RE.match(track_id):
                    continue
                try:
                    self.library.get_entry(track_id)
                    continue                      # a live track keeps its (empty) file
                except MusicLibraryError:
                    pass
                try:
                    if json.loads(path.read_text(encoding="utf-8")) != []:
                        continue
                    path.unlink()
                    removed += 1
                except (OSError, ValueError):
                    continue
        return removed
