"""A stand-in for audio.cpp's `audiocpp_server`, run as a child process by the audio.cpp engine tests:
the flags DPC passes (`--config`, `--host`, `--port`, `--max-loaded-models`, `--idle-unload-ms`, `--log`),
`GET /health`, `POST /v1/models/load`, `POST /v1/tasks/run` and `POST /v1/tasks/unload_all_models`, with
the field names of app/server/api.md and errors in its `Error` shape. As the real server: the config's
`models` are registered at the start (a `lazy` one loads at its first run, and a missing path fails that run;
any other loads at once, and a missing path fails the start), the start exits with code 1 on an empty
`models` unless `ui_management` is on, `/v1/models/load` answers 403 without `ui_management`, and a run of an
id not registered is refused (400). A run of a model whose task is
`asr` answers a transcript (a `gigaam_asr` one answers two `segments` in samples, as GigaAM v4 does; a `qwen3_asr` one answers
`text` and `language`, and `segments` only under the mode `qwen_segments`); any other answers a short Base64 WAV as `audio` and two `named_audio_outputs`
(under the mode `separation`, a run of a `sep` model answers as Mel-Band RoFormer does: only the two
`named_audio_outputs`, `vocals` and `instrumental`, each a short 44.1 kHz stereo WAV whose samples are 1
and 2, so a test can tell them apart; under the mode `ace_music`, a run of a `gen` model of family `ace_music`
answers as ACE Music does: refused without a `text` caption or with audio input, else one `audio`, a 48 kHz
stereo WAV of `duration_sec` seconds (default 30) whose samples are the seed modulo 1000; under the mode `yue2`, a
run of a `gen` model of family `yue2` answers as YuE2 does (docs/models/yue2.md): refused without `options.style` or
with audio input, else one `audio`, a 48 kHz stereo WAV as long as `options.semantic_max_tokens` codes at 25 a second
(default 30 s) whose samples are the seed modulo 1000, a `score` artifact (ABC) and, with `export_semantic`, a
`semantic` artifact (a JSON array of that many codes, `truncated` "true"); an artifact's payload is Base64, as the real
server sends it). Under the same mode the run answers the audio tokenizer's route (docs/models/yue2.md, "Continuing From
a Recording"): `options.semantic_prefix_audio` names a WAV and needs the model's session options
`yue2.audio_tokenizer_gguf` and `yue2.mert_gguf` (500 without them, or when either names a file that is not there);
with `options.stop_after` `prefix` the answer is the `semantic` artifact alone, one code per 25th of a second of the WAV
(`(7 * i + first sample) % 32768`, so a test can tell two sections apart), no audio; `options.semantic_prefix` (a JSON
array, or its text) is forced history: it needs `semantic_max_tokens` at least as long, a `cot` off (else an `abc`),
and the `semantic` artifact of the song starts with it.
Under the mode `ace_step`, a run of a `gen` model of family `ace_step` answers as ACE-Step does
(docs/models/ace_step.md, src/models/ace_step/task_route.cpp): the route is `task_route` (or `route`, or
`options.route`; default `text2music`), `text2music` takes a `text` caption and ignores audio (a 48 kHz stereo WAV of
`duration_sec` seconds, default 30), `cover` and `cover-nofsq` take a caption and need audio (the answer is as long as
the source), `repaint` needs audio and a `repaint_start` and `repaint_end` inside it (as long as the source); the
samples are the seed modulo 1000, so a test can tell the seeds apart; the source must be a 48 kHz stereo WAV as the
engine reads it, else the run is refused (400); another route is refused as `Unsupported ACE-Step route`; the numbers
of `repaint_start` and `repaint_end` are read as `std::to_string(float)` writes them, six decimals). No GPU, no model is
read: a registration or a load only checks that the path exists.
A run whose `request.audio` names a file has `_input_wav` in its recorded body: the rate and channels
read from that file's WAV header (null when it is not a WAV).

A run of a model of family `audio_flamingo` (task `asr`) answers as Music Flamingo 2601 does (src/models/audio_flamingo/
session.cpp, frontend.cpp): refused (500) without audio, with audio over 1200 s and with a `max_tokens` that is not a
positive integer (400); else only `text` (and `timing`): the JSON of `FAKE_FLAMINGO_JSON` (a style description, a default
one when unset) when `options.instruct` asks for a JSON object, else a free description that carries the marker
`FREE-DESCRIPTION` (with the window's seconds when the audio is not a whole song). Modes `flamingo_fenced` (the JSON in a
```json fence), `flamingo_prose` (a sentence, no JSON) and `flamingo_blank_free` (the free description is empty).

A server config with an `api_key` is guarded as the real one is (app/server/README.md "API key", request_guard.h): every
route but `GET /health` (and `OPTIONS`) needs `Authorization: Bearer <key>` (401 with `WWW-Authenticate: Bearer`
otherwise; a request with an `Origin` header is refused first, 403; a POST with a body and no JSON content type, 415).
`GET /v1/models` lists the registered ids. The mode `ignore_api_key` is a build that predates the field: it answers
everything without one.

`FAKE_AUDIOCPP_MODE` (comma-separated): `exit_at_start`, `ignore_api_key`, `ui_management_on` (`/health` says true whatever the
config says),
`fail_run` (400 `invalid_request_error`), `ace_music` (above), `ace_step` (above), `sheetsage2` (a run of a `midi` model of family `sheetsage2`
answers a Base64 ABC `score` artifact and an `events` one; it needs audio input), `yue2` (above), `busy_run` (503 `server_busy`), `unload_fails` (500),
`separation` (above), `asr_by_length` (a run of an `asr` model answers `phrase <ms>` from its input's length; exactly one second answers
`\u2026`; a `gigaam_vad` run answers five spans whatever the mode; a `rosvot` run answers `ROSVOT_NOTES` as JSON whatever the mode), `qwen_segments` and `qwen_refuses_timestamps` (a run of a `qwen3_asr` model, below), `gigaam_empty` and `gigaam_text_only` (a run of a `gigaam_asr` model answers no speech, or a text with no times), `slow_run` (a run answers after `FAKE_AUDIOCPP_SLOW_S` seconds, default 5, the server still answering
other requests meanwhile; `FAKE_AUDIOCPP_SLOW_MODEL` names the one model id whose run is slow).
`FAKE_AUDIOCPP_RECORD`, when set, is a folder where the start (`000-start.json`: argv and the config of the
latest start; every start is one more line of `starts.jsonl`) and each POST body (`<n>-<route>.json`,
numbered on from the files already there, so a restart overwrites none) are written. SIGTERM (POSIX) or SIGBREAK (Windows) stops it
with exit code 0.
"""

import argparse
import asyncio
import base64
import io
import json
import os
import signal
import hmac
import struct
import sys

from aiohttp import web


def is_json_type(content_type: str) -> bool:
    """request_guard.h's rule: the media type (parameters cut) is `application/json` or ends `+json`; a body of any
    other type, or none named, is a 415."""
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")



# SheetSage2's native two-voice dialect with named sections, as the live run gave it.
SHEETSAGE2_ABC = "\n".join([
    "X:1", "T:", "M:4/4", "L:1/16", "Q:1/4=120",
    'V: Vocal clef=treble name="Vocal Melody" snm="Vocal"', 'V: Ins clef=treble name="Ins Melody" snm="Inst."',
    "K:C", "% intro", "V: Vocal", 'Z|', "V: Ins", "c4d4e4f4|",
    "% verse", "V: Vocal", '"C"C4D4E4F4|"G"G4A4B4c4|', "V: Ins", "Z2|",
    "% chorus", "V: Vocal", '"F"c4B4A4G4|"C"F4E4D4C4|', "V: Ins", "e4d4c4B4|Z|", ""])


# What ROSVOT answers for any vocal, in the shape of audio.cpp's own (docs/models/rosvot.md, src/models/rosvot/session.cpp):
# pitch 0 is a rest, start and end are seconds, word_index is one-based. Against SHEETSAGE2_ABC (a bar is 2 s, the intro
# bar is silent) the first note opens the verse, a rest follows it and the last note crosses the verse's barline.
ROSVOT_NOTES = [
    {"pitch": 60, "start": 2.0, "end": 2.5, "word_index": 1},
    {"pitch": 0, "start": 2.5, "end": 3.0, "word_index": 0},
    {"pitch": 64, "start": 3.0, "end": 4.5, "word_index": 2},
]


def log(msg):
    sys.stderr.write(f"[FakeAudioCpp] {msg}\n")
    sys.stderr.flush()


def wav16(n=160, rate=16000, channels=1, sample=0):
    data = struct.pack("<h", sample) * (n * channels)
    out = io.BytesIO()
    out.write(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE")
    out.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * 2 * channels, 2 * channels, 16))
    out.write(b"data" + struct.pack("<I", len(data)) + data)
    return out.getvalue()


def wav_format(path):
    """`{"rate", "channels"}` from a WAV file's `fmt ` chunk, or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except (OSError, TypeError):
        return None
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE" or head[12:16] != b"fmt " or len(head) < 28:
        return None
    channels, rate = struct.unpack("<HI", head[22:28])
    return {"rate": rate, "channels": channels}


def wav_frames(path):
    """The frame count of a PCM WAV (the chunks walked, so a `LIST` chunk before `data`, as ffmpeg writes one, is
    read), or None."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                return None
            channels = bits = 0
            while True:
                chunk = f.read(8)
                if len(chunk) < 8:
                    return None
                cid, size = chunk[:4], struct.unpack("<I", chunk[4:8])[0]
                if cid == b"fmt ":
                    body = f.read(size)
                    channels, bits = struct.unpack("<H", body[2:4])[0], struct.unpack("<H", body[14:16])[0]
                    f.seek(size % 2, 1)
                elif cid == b"data":
                    if not channels or not bits:
                        return None
                    return size // max(1, channels * (bits // 8))
                else:
                    f.seek(size + size % 2, 1)
    except (OSError, TypeError, struct.error):
        return None


def phrase_text(path):
    """Mode `asr_by_length`: what a recognition of this input answers, from its length alone: `phrase <ms>`, and
    `\u2026` (punctuation only) for exactly one second."""
    fmt, frames = wav_format(path), wav_frames(path)
    ms = round(frames * 1000 / fmt["rate"]) if fmt and frames is not None else 0
    return "\u2026" if ms == 1000 else f"phrase {ms}"


def error(status, message, kind):
    return web.json_response({"error": {"message": message, "type": kind}}, status=status)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--max-loaded-models", type=int, default=0)
    ap.add_argument("--idle-unload-ms", type=int, default=0)
    ap.add_argument("--log", action="store_true")
    ap.add_argument("--backend", default=None)   # as the real server (main.cpp): cpu, cuda, metal, ...; only recorded
    args = ap.parse_args()
    with open(args.config, encoding="utf-8") as f:
        config = json.load(f)
    modes = set(filter(None, os.environ.get("FAKE_AUDIOCPP_MODE", "").split(",")))
    record = os.environ.get("FAKE_AUDIOCPP_RECORD")
    counter = {"n": 0}
    if record and os.path.isdir(record):
        counter["n"] = max([int(n[:3]) for n in os.listdir(record) if n[:3].isdigit() and n[3:4] == "-"] or [0])

    def recorded(name, body):
        if record:
            os.makedirs(record, exist_ok=True)
            counter["n"] += 1
            with open(os.path.join(record, f"{counter['n']:03d}-{name}.json"), "w", encoding="utf-8") as f:
                json.dump(body, f)

    if record:
        os.makedirs(record, exist_ok=True)
        with open(os.path.join(record, "000-start.json"), "w", encoding="utf-8") as f:
            json.dump({"argv": sys.argv[1:], "config": config}, f)
        with open(os.path.join(record, "starts.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "config": config}) + "\n")
    log(f"audio.cpp fake listening on {args.host}:{args.port} max_loaded_models={args.max_loaded_models} "
        f"modes={sorted(modes)}")
    if "exit_at_start" in modes:
        sys.exit(3)

    registered = {}   # id -> {path, family, task, mode}
    loaded = []       # resident ids, oldest first
    models = config.get("models")
    if not isinstance(models, list):
        log("server config requires a models array")
        sys.exit(1)
    if not models and not config.get("ui_management"):
        log("server config requires a non-empty models array unless ui_management is enabled")
        sys.exit(1)
    eager = []
    for item in models:
        registered[item["id"]] = {k: item.get(k) for k in ("path", "family", "task", "mode", "session_options")}
        if not item.get("lazy", config.get("lazy_load", False)):
            if not os.path.exists(item.get("path") or ""):
                log(f"model path does not exist: {item.get('path')}")
                sys.exit(1)
            eager.append(item["id"])

    def make_resident(model_id):
        if model_id in loaded:
            loaded.remove(model_id)
        loaded.append(model_id)
        while args.max_loaded_models and len(loaded) > args.max_loaded_models:
            loaded.pop(0)

    for model_id in eager:
        make_resident(model_id)

    async def health(_req):
        return web.json_response({"status": "ok", "backend": "cpu", "models": len(registered), "ui": False,
                                  "ui_management": "ui_management_on" in modes or bool(config.get("ui_management")),
                                  "version": "0.0.0-fake", "git": "fake0000", "git_date": "2026-12-17"})

    async def load(req):
        body = await req.json()
        recorded("models-load", body)
        if not config.get("ui_management"):
            return error(403, "dynamic model management is disabled", "forbidden")
        if not isinstance(body.get("id"), str) or not isinstance(body.get("path"), str):
            return error(400, "id and path are required", "invalid_request_error")
        if not os.path.exists(body["path"]):
            return error(500, f"model path does not exist: {body['path']}", "server_error")
        registered[body["id"]] = {k: body.get(k) for k in ("path", "family", "task", "mode")}
        make_resident(body["id"])
        return web.json_response({"id": body["id"], "loaded": True, "reconfigured": False})

    async def run(req):
        body = await req.json()
        request = body.get("request") or {}
        audio_in = request.get("audio")
        # Enforce read_folders before recording a run or loading a model, matching the real server.
        read_folders = config.get("read_folders")
        if read_folders and "no_read_folders" not in modes:
            opts = request.get("options") or {}
            candidates = [("audio", audio_in), ("options.semantic_prefix_audio", opts.get("semantic_prefix_audio"))]
            roots = [os.path.realpath(f) for f in read_folders]
            for field, val in candidates:
                if not isinstance(val, str) or not val.strip():
                    continue
                resolved = os.path.realpath(val)
                inside = os.path.isabs(val) and any(
                    os.path.commonpath([resolved, root]) == root for root in roots
                )
                if not inside:
                    recorded("read-folders-probe", {"field": field, "model": body.get("model"), "path": val})
                    if "read_folders_wrong_400" in modes:
                        return error(400, f"{field} rejected for another reason", "invalid_request_error")
                    return error(400, f"{field} names a file outside the folders this server may read",
                                 "invalid_request_error")
        recorded("tasks-run", {**body, "_input_wav": wav_format(audio_in), "_input_frames": wav_frames(audio_in)}
                 if audio_in else body)
        model = body.get("model")
        if model not in registered:
            return error(400, f"unknown model id: {model}", "invalid_request_error")
        if "busy_run" in modes:
            return error(503, "model is busy", "server_busy")
        if "fail_run" in modes:
            return error(400, "input sample rate 44100 does not match the model's 16000", "invalid_request_error")
        if model not in loaded and not os.path.exists(registered[model]["path"] or ""):
            return error(500, f"model path does not exist: {registered[model]['path']}", "server_error")
        audio = request.get("audio")
        if audio is not None and not os.path.isfile(audio):
            return error(400, f"audio file not found: {audio}", "invalid_request_error")
        make_resident(model)
        if "crash_on_run" in modes:
            print("[FakeAudioCpp] crashing on /v1/tasks/run on purpose", flush=True)
            os._exit(1)
        if "slow_run" in modes and os.environ.get("FAKE_AUDIOCPP_SLOW_MODEL", model) == model:
            await asyncio.sleep(float(os.environ.get("FAKE_AUDIOCPP_SLOW_S", "5")))
        if "separation" in modes and registered[model]["task"] == "sep":
            def stem(sample):
                return base64.b64encode(wav16(n=4410, rate=44100, channels=2, sample=sample)).decode("ascii")
            return web.json_response({
                "named_audio_outputs": [{"id": "vocals", "audio": stem(1), "sample_rate": 44100, "channels": 2},
                                        {"id": "instrumental", "audio": stem(2), "sample_rate": 44100, "channels": 2}],
                "timing": {"wall_ms": 1.0}})
        if "ace_music" in modes and registered[model]["family"] == "ace_music":
            if registered[model]["task"] != "gen":
                return error(500, "ACE Music requires the gen task", "server_error")
            if not request.get("text") or audio is not None:
                return error(400, "ACE Music requires a caption as text and does not accept audio input",
                             "invalid_request_error")
            seconds = float(request.get("duration_sec", 30))
            song = wav16(n=int(round(seconds * 48000)), rate=48000, channels=2, sample=int(request.get("seed", 42)) % 1000)
            return web.json_response({"audio": base64.b64encode(song).decode("ascii"), "sample_rate": 48000,
                                      "channels": 2, "timing": {"wall_ms": 1.0}})
        if "ace_step" in modes and registered[model]["family"] == "ace_step":
            if registered[model]["task"] != "gen":
                return error(500, "ACE-Step requires the gen task", "server_error")
            options = request.get("options") or {}
            route = request.get("task_route") or request.get("route") or options.get("route") or "text2music"
            if route not in ("text2music", "complete", "lego", "extract", "cover", "cover-nofsq", "repaint"):
                return error(500, f"Unsupported ACE-Step route: {route}", "server_error")
            if not request.get("text"):
                return error(400, "ACE-Step requires text_input", "invalid_request_error")
            seed = int(request.get("seed", 1234))
            if not 0 <= seed <= 4294967295:
                return error(400, "seed must be an unsigned 32-bit integer", "invalid_request_error")
            if route == "text2music":
                if audio is not None:
                    return error(400, "this stand-in refuses source audio on text2music", "invalid_request_error")
                if "short_audio" in modes:
                    frames = int(round(0.05 * 48000))
                else:
                    frames = int(round(float(request.get("duration_sec", 30)) * 48000))
            else:
                if audio is None:
                    return error(500, f"ACE-Step route {route} requires source audio", "server_error")
                fmt = wav_format(audio)
                if fmt != {"rate": 48000, "channels": 2}:
                    return error(400, "ACE-Step reads a 48 kHz stereo WAV", "invalid_request_error")
                frames = wav_frames(audio)
                if frames is None:
                    return error(400, "this stand-in could not read the source's frames", "invalid_request_error")
                if route == "repaint":
                    start, end = request.get("repaint_start"), request.get("repaint_end")
                    if start is None or end is None:
                        return error(500, "ACE-Step repaint requires repainting_start and repainting_end", "server_error")
                    if not (0 <= float(start) < float(end) <= frames / 48000 + 1.0):
                        return error(500, "ACE-Step repaint span is invalid", "server_error")
            song = wav16(n=frames, rate=48000, channels=2, sample=seed % 1000)
            return web.json_response({"audio": base64.b64encode(song).decode("ascii"), "sample_rate": 48000,
                                      "channels": 2, "timing": {"wall_ms": 1.0}})
        if "sheetsage2" in modes and registered[model]["family"] == "sheetsage2":
            # As SheetSage2 answers (measured on the live server): a `score` artifact whose payload is the ABC text
            # as Base64 (as every artifact of the server), and an `events` artifact; the run takes a 48 kHz mono WAV and no options.
            if registered[model]["task"] != "midi":
                return error(500, "SheetSage2 requires the midi task", "server_error")
            if audio is None:
                return error(400, "SheetSage2 requires audio input", "invalid_request_error")
            abc_text = ("X:1\nK:C\n" + "|C D E F|" * 4000) if "big_abc" in modes else SHEETSAGE2_ABC
            return web.json_response({"artifacts": [
                {"id": "score", "kind": "custom", "payload": base64.b64encode(abc_text.encode("utf-8")).decode("ascii"),
                 "meta": {"mime": "text/vnd.abc", "format": "abc"}},
                {"id": "events", "kind": "custom", "payload": "[]", "meta": {"mime": "application/json"}}],
                "timing": {"wall_ms": 1.0}})
        if "yue2" in modes and registered[model]["family"] == "yue2":
            options = request.get("options") or {}
            session = registered[model].get("session_options") or {}
            if registered[model]["task"] != "gen":
                return error(500, "Yue2 requires the gen task", "server_error")
            if not options.get("style"):
                return error(500, "Yue2 requires non-empty style", "server_error")
            if audio is not None:
                return error(500, "Yue2 does not consume audio_input", "server_error")
            for lora_key, scale_key in (("yue2.ar_lora", "yue2.ar_lora_scale"),
                                        ("yue2.nar_lora", "yue2.nar_lora_scale")):
                lora_path = session.get(lora_key)
                if not lora_path:
                    continue
                if not os.path.isfile(lora_path):
                    return error(500, f"failed to load {lora_key}: file not found: {lora_path}", "server_error")
                raw_scale = session.get(scale_key)
                if raw_scale is not None:
                    try:
                        float(raw_scale)
                    except (TypeError, ValueError):
                        return error(500, f"invalid {scale_key}: {raw_scale}", "server_error")
                with open(lora_path, "rb") as lf:
                    head = lf.read(128)
                bad_env = os.environ.get("FAKE_AUDIOCPP_BAD_LORA", "")
                if b"FAKE_BAD_LORA" in head or (bad_env and (bad_env == lora_key or bad_env in lora_path)):
                    return error(500, f"LoRA {lora_key} ({os.path.basename(lora_path)}) matched 0 tensors",
                                 "server_error")
            prefix = options.get("semantic_prefix")
            if isinstance(prefix, str) and prefix.strip():
                try:
                    prefix = json.loads(prefix)
                except ValueError:
                    return error(500, "Yue2 semantic_prefix must be a JSON array", "server_error")
            prefix = prefix if isinstance(prefix, list) else []
            listened = options.get("semantic_prefix_audio")
            if listened and not prefix:
                head, mert = session.get("yue2.audio_tokenizer_gguf"), session.get("yue2.mert_gguf")
                if not head:
                    return error(500, "Yue2 semantic_prefix_audio requires the yue2.audio_tokenizer_gguf session option",
                                 "server_error")
                if not os.path.isfile(head) or not (mert and os.path.isfile(mert)):
                    return error(500, "yue2.mert_gguf is unset or does not exist", "server_error")
                if not os.path.isfile(listened):
                    return error(500, f"Yue2 semantic_prefix_audio does not exist: {listened}", "server_error")
                fmt, count = wav_format(listened), wav_frames(listened)
                if fmt is None or count is None or count < fmt["rate"]:
                    return error(500, "Yue2 semantic_prefix_audio is shorter than one second", "server_error")
                with open(listened, "rb") as f:
                    f.seek(44)
                    first = f.read(2).hex()
                prefix = [(7 * i + int(first or "0", 16)) % 32768 for i in range(round(count / fmt["rate"] * 25))]
                if options.get("stop_after") == "prefix":
                    return web.json_response({"artifacts": [
                        {"id": "semantic", "kind": "custom", "payload": base64.b64encode(json.dumps(prefix).encode()).decode("ascii"),
                         "meta": {"mime": "application/vnd.yue2.semantic+json", "frames": str(len(prefix)),
                                  "truncated": "false"}}],
                        "timing": {"wall_ms": 1.0}})
            if options.get("stop_after") == "prefix":
                return error(500, "Yue2 stop_after=prefix requires semantic_prefix_audio", "server_error")
            frames = int(options.get("semantic_max_tokens", 750))
            if prefix:
                if frames < len(prefix):
                    return error(500, "Yue2 semantic prefix is longer than semantic_max_tokens", "server_error")
                if int(options.get("semantic_min_tokens", 0)) > frames:
                    return error(500, "Yue2 semantic_max_tokens must be at least semantic_min_tokens", "server_error")
                if options.get("cot", "full") != "off" and not options.get("abc"):
                    return error(500, "Yue2 semantic prefix requires abc or abc_file unless cot=off", "server_error")
            seed = int(request.get("seed", 1234))
            song = wav16(n=frames * 48000 // 25, rate=48000, channels=2, sample=seed % 1000)
            def b64(text):
                return base64.b64encode(text.encode("utf-8")).decode("ascii")
            artifacts = [{"id": "score", "kind": "custom", "payload": b64(f"X:1\nT:{seed}\nK:C\nCDEF|"),
                          "meta": {"mime": "text/vnd.abc", "format": "abc", "truncated": "false"}}]
            if options.get("export_semantic") in (True, "true"):
                codes = [int(c) for c in prefix] + [(seed + i) % 32768 for i in range(len(prefix), frames)]
                artifacts.append({"id": "semantic", "kind": "custom", "payload": b64(json.dumps(codes)),
                                  "meta": {"mime": "application/vnd.yue2.semantic+json", "frames": str(frames),
                                           "truncated": "true"}})
            return web.json_response({"audio": base64.b64encode(song).decode("ascii"), "sample_rate": 48000,
                                      "channels": 2, "artifacts": artifacts,
                                      "timing": {"wall_ms": 1.0, "audio_duration_ms": frames * 40.0}})
        if registered[model]["family"] == "rosvot":
            # As ROSVOT answers with `output_format=json` (src/models/rosvot/session.cpp, app/server/server_protocol.cpp):
            # the notes as `text`, as `custom_schema_output` and as the Base64 `result` artifact. Any other format
            # would be a MIDI file, which this stand-in does not make.
            if registered[model]["task"] != "midi":
                return error(500, "ROSVOT requires the midi task", "server_error")
            if audio is None:
                return error(400, "ROSVOT requires audio input", "invalid_request_error")
            if (request.get("options") or {}).get("output_format") != "json":
                return error(400, "this stand-in answers output_format=json only", "invalid_request_error")
            doc = {"notes": ROSVOT_NOTES}
            text = json.dumps(doc)
            return web.json_response({
                "text": text, "custom_schema_output": {"schema": "rosvot-notes-v1", "data": doc},
                "artifacts": [{"id": "result", "kind": "custom", "payload": base64.b64encode(text.encode("utf-8")).decode("ascii"),
                               "meta": {"mime": "application/json", "extension": "json", "format": "rosvot-notes-v1"}}],
                "timing": {"wall_ms": 1.0}})
        if registered[model]["task"] == "vad" and registered[model]["family"] == "gigaam_vad":
            # As GigaAM VAD answers (measured live): `segments` in samples at the input's 16 kHz, `confidence`, and
            # `timing`. Five spans of a 10 s stem; a run of any other length is not asked.
            return web.json_response({"segments": [
                {"start_sample": a, "end_sample": b, "confidence": 0.98} for a, b in (
                    (16000, 48000), (64000, 72000), (80000, 82000), (90000, 130000), (136000, 152000))],
                "timing": {"wall_ms": 1.0}})
        if "whisper_voice" in modes and registered[model]["task"] == "asr" and registered[model]["family"] == "crisperwhisper":
            # Mode `whisper_voice`: Whisper on audio.cpp (family `crisperwhisper`, a plain Whisper checkpoint), for the voice provider. As
            # DPC's own build answers: `language` "auto" detects (FAKE_AUDIOCPP_HEARD, default `ru`) and reports the
            # language it found, any other language is echoed; `text`, `words` (`start_sample`/`end_sample` at 16 kHz)
            # when `return_timestamps`, `timing`. Mode `whisper_upstream`: as an upstream build, `auto` fails the
            # tokenizer lookup (500, assets.cpp) and no other language is detected. Mode `whisper_no_timestamps`:
            # `return_timestamps` is refused (400). The real ASR answer's `timing` has no `audio_duration_ms`: only
            # mode `whisper_audio_duration` adds it; mode `whisper_no_text` answers a body with no `text` (a
            # malformed answer), and mode `whisper_no_speech` answers the real server's "no speech": `text` "" and no words.
            language = request.get("language", "en")
            if language == "auto" and "whisper_upstream" in modes:
                return error(500, "CrisperWhisper tokenizer does not contain <|auto|>", "server_error")
            if request.get("return_timestamps") and "whisper_no_timestamps" in modes:
                return error(400, "return_timestamps is not supported by this stand-in", "invalid_request_error")
            if language == "auto":
                language = os.environ.get("FAKE_AUDIOCPP_HEARD", "ru")
            answer = {"text": "" if "whisper_no_speech" in modes else f"heard in {language}. second part",
                      "language": language, "timing": {"wall_ms": 1.0}}
            if "whisper_audio_duration" in modes:
                answer["timing"]["audio_duration_ms"] = 4000.0
            if "whisper_no_text" in modes:
                del answer["text"]
            if request.get("return_timestamps") and "whisper_no_speech" in modes:
                answer["words"] = []
            elif request.get("return_timestamps"):
                answer["words"] = [
                    {"word": "heard", "start_sample": 16000, "end_sample": 24000},
                    {"word": f"in {language}.", "start_sample": 24000, "end_sample": 40000},
                    {"word": "second", "start_sample": 48000, "end_sample": 56000},
                    {"word": "part", "start_sample": 56000, "end_sample": 64000}]
            return web.json_response(answer)
        if registered[model]["family"] == "audio_flamingo":
            options = request.get("options") or {}
            if registered[model]["task"] != "asr":
                return error(500, "Audio Flamingo requires the asr task", "server_error")
            if audio is None:
                return error(500, "Audio Flamingo requires audio input", "server_error")
            frames = wav_frames(audio)
            if frames is not None and frames > 1200 * 16000:
                return error(500, "Audio Flamingo input exceeds the processor's maximum audio duration", "server_error")
            max_tokens = options.get("max_tokens", 2048)
            if not str(max_tokens).isdigit() or int(max_tokens) < 1:
                return error(400, "max_tokens must be a positive integer", "invalid_request_error")
            instruct = str(options.get("instruct") or "Transcribe the input speech.")
            if "JSON object" in instruct:
                doc = os.environ.get("FAKE_FLAMINGO_JSON") or json.dumps({
                    "genre": "folk", "tags": ["acoustic", "ballad"], "instruments": ["guitar", "voice"],
                    "vocals": "female", "bpm": 92, "key": "A minor", "time_signature": "4/4", "mood": "calm",
                    "style": "folk ballad, acoustic guitar, female vocals, calm, 92 BPM"})
                text = ("```json\n" + doc + "\n```" if "flamingo_fenced" in modes
                        else "This is a song about the sea." if "flamingo_prose" in modes else doc)
            else:
                text = "" if "flamingo_blank_free" in modes else (
                    f"FREE-DESCRIPTION ({(frames or 0) / 16000:.1f} s): a slow folk ballad, a woman sings over a guitar.")
            return web.json_response({"text": text, "timing": {"wall_ms": 1.0}})
        if "asr_by_length" in modes and registered[model]["task"] == "asr":
            return web.json_response({"text": phrase_text(audio), "language": request.get("language", "ru"),
                                      "timing": {"wall_ms": 1.0}})
        if registered[model]["task"] == "asr" and registered[model]["family"] == "gigaam_asr":
            # Mode `gigaam_empty`: silence, as GigaAM answers an instrumental (no text, no words, no segments).
            # Mode `gigaam_text_only`: a text and no times at all (no words, no segments).
            if "gigaam_empty" in modes:
                return web.json_response({"text": "", "words": [], "segments": [],
                                          "timing": {"wall_ms": 1.0, "audio_duration_ms": 10000.0}})
            if "gigaam_text_only" in modes:
                return web.json_response({"text": "first line second line",
                                          "timing": {"wall_ms": 1.0, "audio_duration_ms": 10000.0}})
        if "gigaam_words" in modes and registered[model]["task"] == "asr" and registered[model]["family"] == "gigaam_asr":
            # Mode `gigaam_words`: as GigaAM v4 answers `return_timestamps` (measured live): `words` with
            # `start_sample`/`end_sample` at 16 kHz. "first line" at 1.0-2.4 s, "second line" at 3.0-4.4 s.
            return web.json_response({"text": "first line second line", "words": [
                {"word": w, "start_sample": a, "end_sample": b, "confidence": 0} for w, a, b in (
                    ("first", 16000, 22400), ("line", 24000, 38400), ("second", 48000, 54400),
                    ("line", 56000, 70400))],
                "timing": {"wall_ms": 1.0, "audio_duration_ms": 10000.0}})
        if registered[model]["task"] == "asr" and registered[model]["family"] == "gigaam_asr":
            # As GigaAM v4 answers a long recording (measured live): `text` and `segments` with `start_sample` and
            # `end_sample` at 16 kHz (no `sample_rate` in the result), `confidence` 0, and `timing`. No language is
            # echoed. Two segments, 0-24.8 s and 24.8-30 s.
            return web.json_response({"text": "first line second line", "segments": [
                {"start_sample": 0, "end_sample": 396800, "confidence": 0, "text": "first line"},
                {"start_sample": 396800, "end_sample": 480000, "confidence": 0, "text": "second line"}],
                "timing": {"wall_ms": 1.0, "audio_duration_ms": 30000.0}})
        if registered[model]["task"] == "asr" and registered[model]["family"] == "qwen3_asr":
            # As Qwen3-ASR answers (measured live): `text`, `language`, `timing`, no segments. Mode `qwen_segments`:
            # `return_timestamps` gives `segments` too; mode `qwen_refuses_timestamps`: it is refused (400) without
            # the aligner the real server needs for it.
            if request.get("return_timestamps") and "qwen_refuses_timestamps" in modes:
                return error(400, "return_timestamps requires qwen3_asr.forced_aligner_path", "invalid_request_error")
            answer = {"text": "alpha beta", "language": request.get("language", "ru"),
                      "timing": {"wall_ms": 1.0, "audio_duration_ms": 12000.0}}
            if request.get("return_timestamps") and "qwen_segments" in modes:
                answer["segments"] = [{"start_sample": 16000, "end_sample": 32000, "text": "alpha"},
                                      {"start_sample": 48000, "end_sample": 64000, "text": "beta"}]
            return web.json_response(answer)
        if registered[model]["task"] == "asr":
            return web.json_response({"text": "hello from the fake", "language": request.get("language", "en"),
                                      "timing": {"wall_ms": 1.0, "audio_duration_ms": 10.0, "rtf": 0.1}})
        wav = base64.b64encode(wav16()).decode("ascii")
        return web.json_response({
            "audio": wav, "sample_rate": 16000, "channels": 1,
            "named_audio_outputs": [{"id": "vocals", "audio": wav, "sample_rate": 16000, "channels": 1},
                                    {"id": "instrumental", "audio": wav, "sample_rate": 16000, "channels": 1}],
            "artifacts": [{"id": "fake.state", "kind": "custom", "payload": "AAEC", "meta": {}}],
            "timing": {"wall_ms": 1.0}})

    async def unload_all(_req):
        recorded("tasks-unload_all_models", {})
        if "unload_fails" in modes:
            return error(500, "unload failed", "server_error")
        gone = list(loaded)
        loaded.clear()
        return web.json_response({"unloaded": gone})

    async def list_models(_req):
        return web.json_response({"object": "list", "data": [{"id": m, "object": "model"} for m in registered]})

    api_key = config.get("api_key") if isinstance(config.get("api_key"), str) and config.get("api_key") else None
    if "ignore_api_key" in modes:
        api_key = None

    @web.middleware
    async def guard(req, handler):
        """request_guard.h: with a key, everything but GET /health and OPTIONS is Origin-, key- and content-checked."""
        if api_key is None or req.method == "OPTIONS" or (req.method == "GET" and req.path == "/health"):
            return await handler(req)
        if req.headers.get("Origin"):
            return error(403, "requests that carry an Origin header (web pages) are refused while api_key is set",
                         "forbidden")
        parts = req.headers.get("Authorization", "").strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not hmac.compare_digest(
                parts[1].strip().encode("utf-8"), api_key.encode("utf-8")):
            resp = error(401, "missing or invalid API key; send Authorization: Bearer <api_key>", "authentication_error")
            resp.headers["WWW-Authenticate"] = "Bearer"
            return resp
        if req.method == "POST" and req.can_read_body and not is_json_type(req.headers.get("Content-Type", "")):
            return error(415, "Content-Type must be application/json", "invalid_request_error")
        return await handler(req)

    async def serve():
        app = web.Application(client_max_size=64 * 1024 * 1024, middlewares=[guard])
        app.add_routes([web.get("/health", health), web.get("/v1/models", list_models), web.post("/v1/models/load", load),
                        web.post("/v1/tasks/run", run), web.post("/v1/tasks/unload_all_models", unload_all)])
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, args.host, args.port)
        await site.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_signal(*_):
            loop.call_soon_threadsafe(stop.set)
        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), on_signal)
        await stop.wait()
        log("graceful stop")
        await runner.cleanup()

    asyncio.run(serve())
    sys.exit(0)


if __name__ == "__main__":
    main()
