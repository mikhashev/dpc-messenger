"""The owner's side of one music call a peer makes on this node's engines (ADR-054 S2).

The peer runs the job; this node runs one typed step of it and forgets it (D1). What comes in is
the job's typed params, the seed and the variant (D3): they are checked with the same
`normalize_params_from_text` and `check_params` a local job meets, and the engine request is
rebuilt here with this node's own builder (`runner.build_yue2_body`), so the peer never names a
model file, a step count, a batch size or an adapter split. What goes out is the engine's WAV and
a passport (`provenance.build_passport`). Everything of a call lives in one folder this module
owns (`PeerCallFolder`, D5): removed when the peer acknowledges the output, when the send fails,
and at every start (S2 keeps no call across a restart; the 24 h hold and re-fetch are S3).

Words sent to the peer never carry an engine's own message or log tail: those can hold paths
(`engine_base.with_log_tail`). The reason is logged here; the peer gets the failure class.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import uuid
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
    """One `/synth` on this node's yue2.cpp, inside the caller's lease use: the other music engine
    let go of if idle (`MusicEngines.exclusive`), the engine started for the call's backbone and
    adapters, the job polled to its end and its multipart answer split. Returns `wav` (the engine's
    audio, in `folder`), `replay`, `latent_sha256` and `identity`. Raises `MusicEngineError`,
    `asyncio.TimeoutError` (past `timeout_s`), `CallCancelledByOwner` (this node stopped the engine
    under the call) or what `check` raises (the engine job is cancelled)."""
    backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
    adapters = params.get("adapters") or []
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
                raise MusicEngineError("engine_failed", engine.with_log_tail(f"yue2.cpp /synth job {eid} {status}"))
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
    wav = folder / "output.wav"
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


def engine_output_of(wav: Path, latent_sha256: Optional[str]) -> Dict[str, Any]:
    """The passport's `engine_output` of a WAV: format, rate, channels, bits, length and the hash
    of the engine's bytes. Blocking."""
    info = read_wav_info(wav)
    return {"format": js.ENGINE_OUTPUT_FORMAT, "sample_rate": info.sample_rate, "channels": info.channels,
            "bits": info.bits, "duration_s": info.duration_s, "sha256": _file_sha256(wav),
            "latent_sha256": latent_sha256}


class PeerCallFolder:
    """The one folder of the door's calls (D5): a sub-folder per call, named here (never by the
    peer), removed when the call ends; whatever is left at a start belongs to no call."""

    def __init__(self, dpc_home: Path):
        self.root = music_dir_of(Path(dpc_home)) / FOLDER_NAME

    def new(self) -> Path:
        path = self.root / uuid.uuid4().hex
        path.mkdir(parents=True, exist_ok=False)
        return path

    def remove(self, path: Optional[Path]) -> None:
        if path is None:
            return
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            logger.warning("music call: could not remove the call folder %s", path.name)

    def sweep(self) -> int:
        """Remove every call folder and file left behind; how many entries went."""
        if not self.root.is_dir():
            return 0
        gone = 0
        for entry in list(self.root.iterdir()):
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            gone += 0 if entry.exists() else 1
        return gone

    def entries(self) -> list:
        return sorted(p.name for p in self.root.iterdir()) if self.root.is_dir() else []
