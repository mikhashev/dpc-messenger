"""The owner's side of one music call a peer makes on this node's engines (ADR-054 S2).

The peer runs the job; this node runs one typed step of it and forgets it (D1). What comes in is
the job's typed params, the seed and the variant (D3): they are checked with the same
`normalize_params_from_text` and `check_params` a local job meets, and the engine request is
rebuilt here with this node's own builder (`runner.build_yue2_body`), so the peer never names a
model file, a step count, a batch size or an adapter split. What goes out is the engine's WAV and
a passport (`provenance.build_passport`). Everything of a call lives in one folder this module
owns (`PeerCallFolder`, D5), found by the peer and the request id, with the call's record: removed
when the peer acknowledges the output or cancels; an output the peer did not take, and a failure,
are held for `[music] peer_result_hold_h`, so the same request id is answered again and never runs
twice (D7, S3).

Words sent to the peer never carry an engine's own message or log tail: those can hold paths
(`engine_base.failure`, `with_log_tail`). The reason is logged here; the peer gets the failure class.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from . import job_schemas as js
from .engine_base import MusicEngineError
from .runner import (_file_sha256, _range_sha256, _read_range, build_yue2_body, copy_range, multipart_boundary,
                     read_wav_info, split_multipart_file, variant_seed)
from .store import music_dir_of

logger = logging.getLogger(__name__)

YUE2_SYNTH = "yue2.synth"
# The call kinds this version runs; every other step of `firewall.MUSIC_STEPS` is S3.
CALL_KINDS_BUILT = (YUE2_SYNTH,)
# The job params that travel with a `yue2.synth` call (D3): what the engine request is built from,
# nothing of the job's record (lyrics preparation, who asked, the request text, the seed field).
CALL_PARAM_KEYS = ("engine", "lyrics", "style", "duration_s", "backbone", "cot", "adapters")
MEDIA_FORMAT = "wav"
# One MUSIC_MEDIA_CHUNK's raw bytes; base64 makes it about 350 KB on the wire, far under the frame cap.
MEDIA_CHUNK_BYTES = 256 * 1024
# The largest output this version sends or takes: a 6 min yue2.cpp variant is about 104 MB as wav24.
MEDIA_MAX_BYTES = 256 * 1024 * 1024
# How long the door waits for the peer's MUSIC_CALL_ACK after the last chunk.
ACK_WAIT_S = 120.0
FOLDER_NAME = "peer_calls"
# The call's record in its folder, and its states (ADR-054 D5, D7).
RECORD_NAME = "call.json"
CALL_RUNNING, CALL_DONE, CALL_FAILED = "running", "done", "failed"
OUTPUT_NAME = "output.wav"
# `[music] peer_result_hold_h`: how long a done or failed call is held for the peer to ask again.
HOLD_H_DEFAULT = 24
# What a call found running at a start is answered with: it is never run again (D7).
RESTARTED_TEXT = "the owner's node restarted during the call; it is not run again"

# Failure classes (ADR-054 D7) this version sends.
NOT_SHARED, INVALID_PARAMS, ENGINE_FAILED, TIMED_OUT, PRIVACY_CHECK, CANCELLED_BY_OWNER, OWNER_RESTARTED = (
    "not_shared", "invalid_params", "engine_failed", "timed_out", "privacy_check", "cancelled_by_owner",
    "owner_restarted")
# Engine start refusals that mean the owner's machine is busy now, not that the engine is broken: the peer
# hears `busy` and tries again (`MusicEngineError` codes, `engine_base.py`).
START_REFUSALS_THAT_ARE_BUSY = frozenset({"insufficient_resources", "card_busy"})
# The engine's own exit, as `engine_base` records it; every other stop word is DPC stopping it.
EXITED_ON_ITS_OWN = "exited on its own"


class CallRefused(Exception):
    """A call this node does not run, with the D7 class and words fit for the peer."""

    def __init__(self, failure_class: str, message: str):
        super().__init__(message)
        self.failure_class = failure_class
        self.message = message


class CallCancelledByOwner(Exception):
    """The owner's side stopped the engine under a running call: the owner's Stop, or a restart
    for the owner's own job (ADR-054 Amendment 2: the owner always goes first). The peer may try
    again; nothing is wrong with the engine (D7 `cancelled_by_owner`)."""


def stopped_by_this_node_since(engine: Any, exit_before: Any) -> bool:
    """Whether DPC stopped `engine` after `exit_before` (its `_last_exit` then): a new exit record
    whose word is a stop of DPC's (`ui_stop`, `swap`), not the engine exiting on its own."""
    exit_now = getattr(engine, "_last_exit", None)
    return (exit_now is not exit_before and isinstance(exit_now, dict)
            and exit_now.get("why") != EXITED_ON_ITS_OWN)


def call_params_of(params: Mapping[str, Any]) -> Dict[str, Any]:
    """The typed params a `yue2.synth` call carries, from a job's normalized params (the peer's side)."""
    return {k: params[k] for k in CALL_PARAM_KEYS if k in params}


def rebuild_call(capabilities: Any, engine: Any, kind: Any, raw_params: Any, seed: Any,
                 variant: Any) -> Tuple[Dict[str, Any], bytes, int]:
    """`(params, engine body, variant seed)` of one call, checked and rebuilt here (D3), or
    `CallRefused`. Blocking (it reads the adapters folder): run it off the loop."""
    if kind not in CALL_KINDS_BUILT:
        raise CallRefused(NOT_SHARED, f"this node runs no {str(kind)[:40]} calls in this version")
    if not isinstance(raw_params, Mapping) or set(raw_params) - set(CALL_PARAM_KEYS):
        raise CallRefused(INVALID_PARAMS, "the call carries params a yue2.synth call does not take")
    if raw_params.get("engine") != js.ENGINE_YUE2:
        raise CallRefused(INVALID_PARAMS, "a yue2.synth call names engine yue2")
    if isinstance(seed, bool) or not isinstance(seed, int) or not js.SEED_MIN <= seed <= js.SEED_MAX:
        raise CallRefused(INVALID_PARAMS, "the seed is not a whole number in the seed range")
    if isinstance(variant, bool) or not isinstance(variant, int) or not 1 <= variant <= js.VARIANTS_MAX:
        raise CallRefused(INVALID_PARAMS, f"the variant is not a whole number from 1 to {js.VARIANTS_MAX}")
    try:
        params = js.normalize_params_from_text(dict(raw_params))
        capabilities.check_params(js.GENERATE_FROM_TEXT, params)
    except js.ParamsError as exc:
        # Only the field: the words may quote a param or name a folder, and the door logs no params (D5).
        logger.info("music call refused: invalid %s", exc.field)
        raise CallRefused(INVALID_PARAMS, f"invalid {exc.field}") from None
    from . import audiocpp as ac
    if getattr(engine, "KEY", None) == ac.KEY:
        backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
        if engine.yue2_problem(backbone) is not None:
            raise CallRefused(ENGINE_FAILED, "audio.cpp cannot run YuE2 on this node now")
        adapters = params.get("adapters") or []
        if adapters:
            ok, _why = engine.yue2_adapters_fit(adapters)
            if not ok:
                raise CallRefused(INVALID_PARAMS, "invalid adapters")
            offered = {a["name"]: a for a in engine.yue2_offered_adapters()}
            if any(str(a.get("name")) not in offered for a in adapters):
                raise CallRefused(INVALID_PARAMS, "invalid adapters")
        instrumental_lyrics = engine.yue2_instrumental_lyrics_for(adapters) if adapters else None
        lyrics = params.get("lyrics")
        why = js.yue2_text_overflow(params["style"], lyrics if lyrics is not None else (instrumental_lyrics or ""),
                                    float(params["duration_s"]))
        if why is not None:
            raise CallRefused(INVALID_PARAMS, "the lyrics and style do not fit the engine's context")
        from .runner import build_yue2_audiocpp_body
        vseed = variant_seed(seed, variant - 1)
        return params, build_yue2_audiocpp_body(params, vseed, instrumental_lyrics=instrumental_lyrics), vseed
    if capabilities.unsupported_reason(js.GENERATE_FROM_TEXT, params) is not None:
        raise CallRefused(ENGINE_FAILED, "yue2.cpp cannot run on this node now")
    try:
        request_adapters = engine.request_adapters(params.get("adapters") or [])
    except MusicEngineError:
        raise CallRefused(INVALID_PARAMS, "invalid adapters") from None
    instrumental_lyrics = engine.instrumental_lyrics_for(params.get("adapters") or [])
    lyrics = params.get("lyrics")
    why = js.yue2_text_overflow(params["style"], lyrics if lyrics is not None else (instrumental_lyrics or ""),
                                float(params["duration_s"]))
    if why is not None:
        raise CallRefused(INVALID_PARAMS, "the lyrics and style do not fit the engine's context")
    vseed = variant_seed(seed, variant - 1)
    return params, build_yue2_body(params, vseed, request_adapters, instrumental_lyrics), vseed


def expected_s_of(params: Mapping[str, Any]) -> Optional[float]:
    """How long one variant holds the card, for the lease (a call is one variant)."""
    return js.music_expected_s({**params, "variants": 1})


async def run_yue2_synth(engines: Any, engine: Any, params: Mapping[str, Any], body: bytes, folder: Path, *,
                         timeout_s: float, poll_s: float = 0.5,
                         check: Optional[Callable[[], Awaitable[None]]] = None) -> Dict[str, Any]:
    """One YuE2 synth on this node's yue2.cpp or audio.cpp, inside the caller's lease use: the other
    music engine let go of if idle (`MusicEngines.exclusive`), the engine started for the call's backbone
    and adapters, the request run to its end. Returns `wav`, `replay`, `latent_sha256` and `identity`
    (plus `precision` and `engine` on audio.cpp). Raises `MusicEngineError`, `asyncio.TimeoutError`
    (past `timeout_s`), `CallCancelledByOwner` (this node stopped the engine under the call) or what
    `check` raises (the engine work is cancelled/stopped without misclassifying it as owner stop)."""
    from . import audiocpp as ac
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    adapters = params.get("adapters") or []
    if getattr(engine, "KEY", None) == ac.KEY:
        return await _synth_on_audiocpp(engines, engine, backbone, adapters, body, folder,
                                        timeout_s=timeout_s, poll_s=poll_s, check=check)
    async with engines.exclusive(js.ENGINE_YUE2, check=check):
        await engine.start(backbone=backbone, adapters=adapters)
    exit_before = getattr(engine, "_last_exit", None)
    try:
        return await _synth_on_a_started_engine(engine, backbone, adapters, body, folder,
                                                timeout_s=timeout_s, poll_s=poll_s, check=check)
    except asyncio.TimeoutError:
        raise
    except Exception as exc:
        if stopped_by_this_node_since(engine, exit_before):
            raise CallCancelledByOwner(f"{getattr(engine, '_last_exit', {}).get('why')} under the call") from exc
        raise


async def _synth_on_audiocpp(engines: Any, engine: Any, backbone: str, adapters: Any, body: bytes, folder: Path, *,
                             timeout_s: float, poll_s: float,
                             check: Optional[Callable[[], Awaitable[None]]]) -> Dict[str, Any]:
    from . import audiocpp as ac
    from .capabilities import yue2_audiocpp_model_entry
    from .runner import yue2_audiocpp_replay
    precision = await asyncio.to_thread(engine.yue2_precision, backbone)
    if precision is None:
        raise MusicEngineError("not_installed", engine.yue2_problem(backbone) or f"no {backbone} package")
    mismatch = await asyncio.to_thread(engine.package_pin_problem, ac.YUE2_FAMILY, precision, backbone)
    if mismatch:
        raise MusicEngineError("not_installed", mismatch)
    ar_lora = nar_lora = None
    if adapters:
        if engine.alive() and await asyncio.to_thread(engine.yue2_adapters_need_refresh, adapters):
            engine.card_lease.mark_starting()
            await engine.stop("swap", keep_the_card=True)
        await asyncio.to_thread(engine.prepare_yue2_adapters)
        ar_lora, nar_lora = await asyncio.to_thread(engine.yue2_adapter_slots, adapters)
    registration = engine.yue2_registration(backbone, precision, ar_lora=ar_lora, nar_lora=nar_lora)
    async with engines.exclusive(ac.KEY, check=check):
        await engine.start(models=[registration])
    sent = json.loads(body.decode("utf-8"))
    wav = folder / OUTPUT_NAME
    exit_before = getattr(engine, "_last_exit", None)
    peer_cancelled = False
    timed_out = False
    run_task = asyncio.create_task(engine.run_task(sent["model"], sent["request"], dest=wav, timeout_s=timeout_s))

    async def _poll_cancel() -> None:
        while True:
            if check is not None:
                await check()
            await asyncio.sleep(poll_s)

    poll_task = asyncio.create_task(_poll_cancel()) if check is not None else None
    try:
        if poll_task is None:
            result = await asyncio.wait_for(asyncio.shield(run_task), timeout=timeout_s)
        else:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout_s
            done, _pending = await asyncio.wait({run_task, poll_task}, timeout=timeout_s,
                                                return_when=asyncio.FIRST_COMPLETED)
            if poll_task in done:
                peer_cancelled = True
                # Shielded stop so a peer cancel stops audio.cpp cleanly and never reads as owner stop.
                await ac.stop_shielded_from_a_cancel(engine, ac.CANCEL_STOP, keep_the_card=True,
                                                    what="peer music call cancel")
                run_task.cancel()
                try:
                    await run_task
                except (BaseException, asyncio.CancelledError):
                    pass
                poll_task.result()  # re-raises check()'s exception (e.g. _PeerCancelled)
                raise RuntimeError("peer cancel poll exited unexpectedly")
            if run_task not in done:
                timed_out = True
                await ac.stop_shielded_from_a_cancel(engine, ac.CANCEL_STOP, keep_the_card=True,
                                                    what="peer music call timeout")
                run_task.cancel()
                try:
                    await run_task
                except (BaseException, asyncio.CancelledError):
                    pass
                raise asyncio.TimeoutError(f"audio.cpp YuE2 call did not finish within {timeout_s:g} s")
            if loop.time() > deadline and not run_task.done():
                timed_out = True
                raise asyncio.TimeoutError(f"audio.cpp YuE2 call did not finish within {timeout_s:g} s")
            result = run_task.result()
    except asyncio.TimeoutError:
        if not timed_out:
            await ac.stop_shielded_from_a_cancel(engine, ac.CANCEL_STOP, keep_the_card=True,
                                                what="peer music call timeout")
        raise
    except Exception as exc:
        if not peer_cancelled and stopped_by_this_node_since(engine, exit_before):
            raise CallCancelledByOwner(f"{getattr(engine, '_last_exit', {}).get('why')} under the call") from exc
        raise
    finally:
        if poll_task is not None and not poll_task.done():
            poll_task.cancel()
            try:
                await poll_task
            except (BaseException, asyncio.CancelledError):
                pass
        if not run_task.done():
            run_task.cancel()
    if not wav.is_file():
        raise MusicEngineError("engine_failed", "audio.cpp YuE2 call returned no audio")
    replay = yue2_audiocpp_replay(result)
    files = {"model": engine.package_path(precision.package)}
    files.update({"vae": engine.package_path(f) for f in precision.companions if f == ac.YUE2_STOCK_VAE})
    identity = await asyncio.to_thread(engine.identity, packages=files, adapters=adapters)
    model = identity["models"]["model"]
    model.update({**yue2_audiocpp_model_entry(backbone, precision.precision, model.get("file")),
                  "size_bytes": model.get("bytes")})
    if "vae" in identity["models"]:
        from ..managers import music_model_fetcher as mmf
        pinned = mmf.for_package(ac.YUE2_FAMILY, backbone).COMPANIONS[ac.YUE2_STOCK_VAE.as_posix()]
        vae = identity["models"]["vae"]
        vae.update({"name": "YuE2 VAE", "size_bytes": vae.get("bytes"),
                    "source_url": f"https://huggingface.co/{pinned.repo}/blob/{pinned.revision}/{pinned.name}",
                    "licence_url": ac.package_licence_url(ac.YUE2_FAMILY, backbone),
                    "licence": ac.package_licence(ac.YUE2_FAMILY, backbone)})
    return {"wav": wav, "replay": replay, "latent_sha256": None, "identity": identity,
            "precision": precision.precision, "engine": ac.ENGINE_ID}


async def _synth_on_a_started_engine(engine: Any, backbone: str, adapters: Any, body: bytes, folder: Path, *,
                                     timeout_s: float, poll_s: float,
                                     check: Optional[Callable[[], Awaitable[None]]]) -> Dict[str, Any]:
    eid = await engine.submit("/synth", body)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    try:
        while True:
            if check is not None:
                await check()
            status = await engine.job_status(eid)
            if status == "done":
                break
            if status in ("failed", "cancelled"):
                raise MusicEngineError("engine_failed", engine.failure(f"yue2.cpp /synth job {eid} {status}", eid))
            if loop.time() > deadline:
                raise asyncio.TimeoutError(f"yue2.cpp /synth job {eid} did not finish within {timeout_s:g} s")
            await asyncio.sleep(poll_s)
    except BaseException:
        if engine.alive():
            try:
                await engine.cancel(eid)
            except Exception:
                logger.warning("music call: cancelling yue2.cpp job %s failed", eid, exc_info=True)
        raise
    multipart = folder / "synth.multipart.part"
    ctype, _ = await engine.fetch_result(eid, multipart)
    parts = await asyncio.to_thread(split_multipart_file, multipart, multipart_boundary(ctype))
    audio = [(h, s, e) for h, s, e in parts if "audio/" in h.lower()]
    replays = [(h, s, e) for h, s, e in parts if "application/json" in h.lower()]
    latents = [(h, s, e) for h, s, e in parts if "application/octet-stream" in h.lower()]
    if len(audio) != 1:
        raise MusicEngineError("engine_failed", f"yue2.cpp returned {len(audio)} audio part(s) for one song")
    wav = folder / OUTPUT_NAME
    await asyncio.to_thread(copy_range, multipart, audio[0][1], audio[0][2], wav)
    replay: Dict[str, Any] = {}
    if replays:
        raw = await asyncio.to_thread(_read_range, multipart, replays[0][1], replays[0][2])
        try:
            loaded = json.loads(raw.decode("utf-8"))
            replay = loaded if isinstance(loaded, dict) else {}
        except (ValueError, UnicodeDecodeError):
            logger.warning("music call: the engine's replay request is not JSON")
    latent_sha = (await asyncio.to_thread(_range_sha256, multipart, latents[0][1], latents[0][2])
                  if latents else None)
    multipart.unlink(missing_ok=True)
    identity = await asyncio.to_thread(lambda: engine.identity(backbone=backbone, adapters=adapters))
    return {"wav": wav, "replay": replay, "latent_sha256": latent_sha, "identity": identity}


def engine_output_of(wav: Path, latent_sha256: Optional[str], *, fmt: Optional[str] = None) -> Dict[str, Any]:
    """The passport's `engine_output` of a WAV: format, rate, channels, bits, length and the hash
    of the engine's bytes. Blocking."""
    info = read_wav_info(wav)
    return {"format": fmt or js.ENGINE_OUTPUT_FORMAT, "sample_rate": info.sample_rate, "channels": info.channels,
            "bits": info.bits, "duration_s": info.duration_s, "sha256": _file_sha256(wav),
            "latent_sha256": latent_sha256}


def hold_hours_of(raw: Any) -> float:
    """`[music] peer_result_hold_h` as a positive number of hours, else the default with a warning."""
    try:
        value = float(str(raw).strip())
        if math.isfinite(value) and value > 0:
            return value
    except (TypeError, ValueError):
        pass
    logger.warning("[music] peer_result_hold_h %r is not a positive number of hours; using %s", raw, HOLD_H_DEFAULT)
    return float(HOLD_H_DEFAULT)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _past_its_hold(record: Mapping[str, Any], now: datetime) -> bool:
    """A call no longer running whose `hold_until` has passed, or is missing or unreadable."""
    if record.get("state") == CALL_RUNNING:
        return False
    try:
        until = datetime.fromisoformat(str(record.get("hold_until")).replace("Z", "+00:00"))
    except ValueError:
        return True
    if until.tzinfo is None:
        return True
    return until <= now


class PeerCallFolder:
    """The one folder of the door's calls (D5): a sub-folder per call, named here from the peer and
    its request id (never a path the peer wrote), holding the call's record (`call.json`) and its
    output. A call's record is how the same request id is answered again (D7)."""

    def __init__(self, dpc_home: Path):
        self.root = music_dir_of(Path(dpc_home)) / FOLDER_NAME

    def for_call(self, peer_id: str, request_id: str) -> Path:
        digest = hashlib.sha256(f"{peer_id}\n{request_id}".encode("utf-8")).hexdigest()
        return self.root / digest[:32]

    def open_call(self, peer_id: str, request_id: str, kind: str) -> Path:
        """The call's folder, emptied, with a `running` record."""
        path = self.for_call(peer_id, request_id)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        path.mkdir(parents=True, exist_ok=True)
        self.write_record(path, {"request_id": request_id, "peer_id": peer_id, "kind": kind,
                                 "state": CALL_RUNNING})
        return path

    @staticmethod
    def write_record(path: Path, record: Mapping[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
        """Write the call's record atomically (a temp file, then `os.replace`)."""
        out = {**record, "updated_at": _iso(now or datetime.now(timezone.utc))}
        tmp = path / (RECORD_NAME + ".tmp")
        tmp.write_bytes(json.dumps(out, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        os.replace(tmp, path / RECORD_NAME)
        return out

    @staticmethod
    def read_record(path: Path) -> Optional[Dict[str, Any]]:
        try:
            record = json.loads((path / RECORD_NAME).read_bytes().decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        if not isinstance(record, dict) or record.get("state") not in (CALL_RUNNING, CALL_DONE, CALL_FAILED):
            return None
        if not isinstance(record.get("peer_id"), str) or not isinstance(record.get("request_id"), str):
            return None
        return record

    def hold(self, path: Path, record: Mapping[str, Any], hold_s: float, now: Optional[datetime] = None,
             **fields: Any) -> Dict[str, Any]:
        """Write the record as no longer running, held `hold_s` from now; `fields` change it. A failed
        call keeps no output."""
        now = now or datetime.now(timezone.utc)
        out = {**record, **fields, "hold_until": _iso(now + timedelta(seconds=hold_s))}
        if out.get("state") == CALL_FAILED:
            for entry in list(path.iterdir()):
                if entry.name == RECORD_NAME:
                    continue
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        return self.write_record(path, out, now)

    def lookup(self, peer_id: str, request_id: str,
               now: Optional[datetime] = None) -> Optional[Tuple[Path, Dict[str, Any]]]:
        """`(folder, record)` of this peer's call, or None; a record past its hold is removed and
        reads as none."""
        path = self.for_call(peer_id, request_id)
        record = self.read_record(path)
        if record is None or record["peer_id"] != peer_id or record["request_id"] != request_id:
            return None
        if _past_its_hold(record, now or datetime.now(timezone.utc)):
            self.remove(path)
            return None
        return path, record

    def remove(self, path: Optional[Path]) -> None:
        if path is None:
            return
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            logger.warning("music call: could not remove the call folder %s", path.name)

    def sweep(self, hold_s: float, now: Optional[datetime] = None) -> Tuple[int, int]:
        """At a start: a call still `running` was cut by the restart and becomes failed
        `owner_restarted`, held and never run again; a call past its hold, a folder without a
        readable record and any loose file go. `(entries removed, calls turned owner_restarted)`."""
        if not self.root.is_dir():
            return 0, 0
        now = now or datetime.now(timezone.utc)
        gone = restarted = 0
        for entry in list(self.root.iterdir()):
            record = self.read_record(entry) if entry.is_dir() else None
            if record is not None and record["state"] == CALL_RUNNING:
                self.hold(entry, record, hold_s, now, state=CALL_FAILED, error=RESTARTED_TEXT,
                          **{"class": OWNER_RESTARTED})
                restarted += 1
                continue
            servable = record is not None and (record["state"] != CALL_DONE
                                               or (entry / str(record.get("output") or "")).is_file())
            if servable and not _past_its_hold(record, now):
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            gone += 0 if entry.exists() else 1
        return gone, restarted

    def entries(self) -> list:
        return sorted(p.name for p in self.root.iterdir()) if self.root.is_dir() else []
