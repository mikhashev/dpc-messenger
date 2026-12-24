---
adr: 058
title: "Run DPC's audio models on one engine, audio.cpp"
status: accepted
date: 2026-12-17
axis: reach
deciders: [Mike]
consulted: [Anti, CC]
informed: [Zcode]
depends_on: [ADR-051, ADR-052]
related: [ADR-044, ADR-046, ADR-055, ADR-057]
supersedes: []
session: "DPC Project group chat, 2026-12-17, team chat 469-539, and CC session of the same day"
---

# ADR-058 — DPC's audio models run on one engine, audio.cpp

> **Accepted, 2026-12-17 (Mike, team chat 482, 484, 525-526, 532, 534, 539).** The direction
> and the order are decided; the supervisor's shape (section "Not decided") is settled at the
> first slice. What is built is in Implementation Status. Epic:
> DPC-RUNS-ITS-AUDIO-MODELS-ON-FIVE-SEPARATE-ENGINES-INSTEAD-OF-ONE-AUDIO-CPP.

## Context and Problem Statement

On 2026-12-17 DPC ran its audio models on separate programs, each with its own build,
launcher, fetcher, API and test doubles: yue2.cpp (YuE2 songs, covers, same style),
acestep.cpp (ACE-Step songs and region edits), a Python venv with torch for vocal separation
(419c4707), transformers Whisper in the backend and in the model child (voice messages, lyrics
Transcribe, same-style section words), and acemusic.cpp was about to become a fifth. ADR-051's
amendment of 2026-12-12 had DPC's CI build yue2.cpp and acestep.cpp for three operating
systems; that was not done. Text-to-speech, which DPC will need, had no engine at all.

audio.cpp (github.com/0xShug0/audio.cpp, Apache-2.0, ShugoAI LLC) is one ggml engine with a CLI
and an HTTP server for 171 model families, released weekly with prebuilt builds for Windows
(CUDA 12.4 and 13.3, Vulkan, CPU), Linux and macOS, an OpenAPI contract
(`app/server/server_contract.json`), model load and unload by request, a cap on resident
models and an idle unload that is off by default (`idle_unload_ms` 0; a lazily loaded model
stays resident until the server exits otherwise). Model weights keep their own licences (its `docs/model_licenses.md`).

## Decision

1. **audio.cpp is the engine for DPC's audio models**: music generation, vocal separation,
   speech to text and text to speech. Mike: everything moves to audio.cpp (team chat 526); one
   engine on every platform is the point (team chat 482).
2. **A model stays on its old engine only while audio.cpp lacks what DPC uses**, or until the
   move is checked, and each such case is named with the card that closes it. On 2026-12-17
   there are three:
   - **YuE2 same style** needs the source's section turned into semantic tokens; audio.cpp's
     YuE2 continues from `semantic_prefix` but has no audio-to-token route. Same style stays on
     yue2.cpp until it has (AUDIO-CPP-YUE2-CANNOT-TURN-AUDIO-INTO-SEMANTIC-TOKENS-SO-SAME-STYLE-CANNOT-MOVE;
     DPC's own build has it since 2026-12-17 and the fourth YuE2 slice of Implementation Status uses it).
   - **Whisper language**: audio.cpp's Whisper (the crisperwhisper family) does not detect the
     language and defaults to English, so Russian speech comes back translated. Speech to text
     stays on transformers Whisper (which reports the language since 14051fb7) until it does
     (AUDIO-CPP-WHISPER-CANNOT-DETECT-THE-LANGUAGE-SO-SPEECH-WITHOUT-ONE-COMES-BACK-TRANSLATED).
   - **ACE-Step 1.5** (acestep.cpp) is the music player's second song engine and its only
     region-edit engine (regenerate region, fix seam: `repaint`); audio.cpp documents text2music,
     cover and repaint routes for it, but the trial did not run them (Mike left ACE-Step out of
     the second wave, team chat 517). acestep.cpp stays until they are checked
     (ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED).
3. **DPC closes the gaps upstream itself**: CC builds each in a local branch of audio.cpp,
   validates it by running it, and only then, with Mike's word, forks and opens a pull request
   (team chat 529, 532, 534). Mike and Anti review.
4. **ACE Music V1 Flash runs through audio.cpp, not acemusic.cpp** (Mike, team chat 526,
   option (a)), though audio.cpp's ACE Music was slower in the trial (22.1-22.6 s against
   12.6-14.8 s per 60 s) and has no cover yet: one engine over a fourth wrapper.
5. **The release is pinned** by tag, asset name, sha256 and size per platform, as DPC pins
   llama.cpp and Strata (the sha256 is the `digest` GitHub's release API gives per asset; the
   release carries no checksum file of its own); **model packages are pinned** per variant and chosen by the person
   (ADR-051 amendment of 2026-12-17). Downloads go through the consent dialog with the
   licence; the ACE Music licence's attribution link (acemusic.ai) is shown where it requires.
6. **The order**: the supervisor and fetcher; vocal separation (and the venv removed); ACE
   Music; YuE2 except same style; the two upstream pull requests; speech to text; text to
   speech once Mike says where DPC speaks; Magenta RealTime 3 later; then the old engines are
   removed as each move is observed.
7. **ADR-051's CI-build plan for the music engines is withdrawn**: audio.cpp publishes its own
   builds, and DPC pins them instead of building yue2.cpp and acestep.cpp. Until an upstream
   release carries DPC's changes, DPC builds and publishes its own audio.cpp instead (amendment
   of 2026-12-17, "DPC publishes its own audio.cpp build").

### Rationale

The trial of 2026-12-17 (Anti, team chat 508, 516, 521; the card
WHETHER-AUDIO-CPP-CAN-REPLACE-OUR-PYTHON-VOCAL-SEPARATOR-AND-THE-SEPARATE-MUSIC-ENGINES-IS-UNMEASURED)
measured on this node: Mel-Band RoFormer 2.4-6.6 times faster than the Python separator at
1.75 against 3.9 GiB of VRAM, the vocals within cosine 0.997-0.999 of ours; YuE2 RS-FTW 4.6B
v2 singing Russian, covering from ABC and continuing from tokens at 4.3-4.5 times real time;
Whisper Q8_0 at 1.1-1.3 GiB and a one-second cold start against transformers Whisper's
4.8-13.5 GiB and 84 s on the same text; Qwen3-TTS speaking Russian. Mike listened to every output
and found them excellent (team chat 519, 522). One engine removes four launchers, four
fetchers and four sets of test doubles, and its builds remove a CI DPC had not built.

## Consequences

- DPC depends on a project that changes weekly; the pin and an upgrade step (as for Strata)
  are what keep a release from changing under a user.
- ACE Music is slower than it would be on acemusic.cpp, and its cover waits for audio.cpp.
- Until the three cases close, yue2.cpp, acestep.cpp and transformers Whisper stay installed
  beside audio.cpp.
- **audio.cpp's release builds take WAV only, at the model's own rate** (MP3, Opus and FLAC need
  frontend modules the release does not carry, and it has no libsoxr): Mel-Band RoFormer wants
  44.1 kHz, Whisper and Qwen3-ASR 16 kHz mono, Magenta RealTime 3 48 kHz (it fails on 44.1 kHz).
  DPC converts with ffmpeg before every call, as it already does for the music engines (Anti,
  team chat 521, 542).
- **The Windows CUDA build needs its runtime**: the `cudart` archive of the same release
  (549 MiB for CUDA 13.3) beside the 274 MiB binary, unless a CUDA toolkit is installed (it is
  on the owner's node, which is why the trial needed none); the fetcher pins both, or the
  Vulkan build where CUDA is absent. Linux has no plain CUDA build in the release (CPU,
  Vulkan, a `cuda12.8-colab` build and two ROCm builds marked test); macOS has arm64 Metal and
  x64 CPU.
- **The card is shared, and work comes during a turn** (Mike, team chat 548): agents already
  use the card through its queue while they answer. The server holds a model until it is told
  to unload, so DPC unloads when its lease is let go (as for ComfyUI); and a voice message's
  transcription must not wait behind a song's render, nor unload the song's model under
  `max_loaded_models` 1 (Whisper today runs outside the card queue,
  WHISPER-RUNS-OUTSIDE-THE-CARD-QUEUE-...). How both hold is settled with the supervisor.
  The supervisor's one lease for every model (`music:audiocpp`, refused while a job runs) is a
  stopgap until speech to text moves here: that slice gives small models a lease and a process
  of their own, or admits them beside a render by their measured peak (ADR-052 L11), before
  Whisper runs on audio.cpp (Zcode, team chat 627).
- The acemusic.cpp build and its model files (downloaded for the trial) have no place in this
  plan; they are removed once Mike agrees.
- Model packages are audio.cpp's own single-file GGUFs; the files DPC downloaded for yue2.cpp,
  acestep.cpp, acemusic.cpp and the Python separator are not reused (Anti, team chat 516).

## Not decided


- The supervisor's shape: one long-lived `audiocpp_server` under the card lease with
  `max_loaded_models` 1, or per-task CLI runs; settled at the first slice against the card
  lease (ADR-052) and the process registry (ADR-046).
- Where DPC speaks (text to speech) and where live accompaniment (Magenta RealTime 3) goes.
- transformers Whisper's memory: PyTorch reserved 4.8 GiB on 12 s of speech and 13.5 GiB
  (13.8 GiB by nvidia-smi) on a 60 s song in 30 s chunks at batch size 16 (Anti, team chat 542);
  whether that is the batch size, measured once, not yet checked.
- Leaning to the server (Anti, team chat 542): a cold ACE Music load costs 5-6 s per CLI run,
  and streaming (TTS, Magenta) exists only through `audiocpp_server` (SSE).
- YuE2 cover's score: yue2.cpp transcribes the source to ABC (`/transcribe`, SheetSage2 and MERT);
  audio.cpp has SheetSage2 (CC BY-NC 4.0) but the trial did not run it, so it is checked before
  yue2.cpp's cover moves.

## Implementation Status

Slice 1 of DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE built: `music/audiocpp.py` supervises one long-lived `audiocpp_server` (the supervisor's shape
of "Not decided", first option) as the music engine `audiocpp` under the card lease
`music:audiocpp`, with `max_loaded_models` 1, lazy loading, no idle unload of its own and model
management on (a model loads by path; turned off since, see below); a yield unloads the model and stops the server (its CUDA context stays
otherwise; a start costs under a second), every stop unloads first; `load_model`, `run_task` and `unload_all_models` calls, and an ffmpeg conversion
to the model's rate before a run; `[music] audiocpp_binary`, `audiocpp_port` (9993),
`audiocpp_idle_stop_s`. No fetcher installs it yet.

Slice 2, VOCAL-SEPARATION-RUNS-IN-A-PYTHON-VENV-WITH-TORCH-THAT-AUDIO-CPP-MAKES-UNNECESSARY, built:
`separate_vocals` runs on audio.cpp when the server binary and the Mel-Band RoFormer package
(`Mel-Band-RoFormer-GGUF/mel-band-roformer-f16.gguf` under the new `[music] audiocpp_models_dir`,
default `<DPC home>/models/audio-cpp`) are both there: the package loads as family
`mel_band_roformer`, task `sep`; the track goes as a 44.1 kHz stereo WAV; the named outputs `vocals`
and `instrumental` become the takes `vocal` and `accompaniment`, under the lease `music:audiocpp`
(`vocal_separator_device = cpu` keeps it off audio.cpp since the review fixes of 2026-12-17: the Python
venv runs it, or without the venv the job is refused with the reason; Mike's call, team chat 631). The provenance names audio.cpp's version and commit, the
package by name and sha256, and its MIT weights beside audio.cpp's Apache-2.0. Without the binary or
the package the Python venv runs it as before, and the capability's reason says why; with neither, the
job is refused naming both. The venv stays until THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM.

Slice 3, ACE-MUSIC-V1-FLASH-IS-NOT-IN-THE-MUSIC-PLAYER, built for a new song from text only (cover and
continuation are a later card): the `generate_from_text` engine `acemusic` (CC's word) loads
`ACE-Music-V1-Flash-GGUF/ace-music-v1-flash-q8_0.gguf` from `[music] audiocpp_models_dir` as family
`ace_music`, task `gen`, and runs one `POST /v1/tasks/run` per variant with `text` (the style), `lyrics`,
`language` (the vocal language when known), `duration_sec`, `seed` (`seed + i`), `num_inference_steps` 15 and
`options.sampler_mode` `ab3`, under the lease `music:audiocpp`; each 48 kHz WAV becomes a FLAC take whose record
names the build, the package and its sha256, and the weights' licence `ace-music-v1-flash-community` with the
credit it asks for. The capability report offers it only with the server and the package, a reason otherwise;
it is never `[music] default_engine` (the song jobs' default too). Decision 5's credit: a clickable "ACE Music"
link to acemusic.ai in the Create form while ACE Music is chosen or can run, on its takes in review, in the
agent's approval card and in README.md; DPC has no About or Credits screen. Settings: none new; the precision
stays Q8_0 in code until A-MUSIC-ENGINE-LOADS-ONLY-THE-PRECISION-ITS-CODE-NAMES-SO-THE-PERSON-CANNOT-CHOOSE-ANOTHER
(chosen in `[music]` since slice 4).

Slice 4, the model packages through the consent dialog (DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE,
and for these two packages A-MUSIC-ENGINE-LOADS-ONLY-THE-PRECISION-ITS-CODE-NAMES-SO-THE-PERSON-CANNOT-CHOOSE-ANOTHER),
built: every precision audio.cpp offers for the two packages DPC runs is pinned by repository, commit, sha256 and
size in `managers/music_model_fetcher.py` (Mel-Band RoFormer F16 and Q8_0 from `audio-cpp/audio.cpp-gguf` at
`6cfb9fb9`; ACE Music V1 Flash Q4_0, Q8_0 and F16 from `audio-cpp/ACE-Music-V1-Flash-GGUF` at `61ee69f3`, the
repositories audio.cpp's model manager names; the F16 and Q8_0 files on the owner's node matched by size and
sha256 on 2026-12-17). `[music] audiocpp_mel_band_roformer_precision` (`f16` default) and
`audiocpp_ace_music_precision` (`q8_0` default) choose what the engine loads, read at every job; a word audio.cpp
does not offer is logged and the default used. The downloads `audiocpp-mel-band-roformer-models` and
`audiocpp-ace-music-models` go through the consent dialog with the chosen precision, its size and expected peak
VRAM (measured only for Mel-Band F16, 1.75 GiB, and ACE Music Q8_0, 9.3 GiB for 60 s; the rest say "unmeasured")
and the weights' licence (MIT; the ACE Music v1 Flash Community License with its credit and commercial
conditions), resuming a cut file and deleting one whose sha256 differs. The engine settings list each precision
and offer Download beside the audio.cpp fields; Create's "Install model files" offers ACE Music's; the capability
reasons name the missing package without a path and point to the button. The server binary is still not
downloaded (DPC-HAS-NO-CI-THAT-BUILDS-AND-PUBLISHES-ITS-OWN-AUDIO-CPP-FOR-THREE-SYSTEMS), and the reason says so.
Not done: the note when a precision is larger than the card (ADR-051 amendment of 2026-12-17).

Model management off (Mike's call, team chat 630-631, option 2(b); found by Zcode, team chat 627, and Anti,
team chat 629): with `ui_management` on, the server also served `/v1/ui/...` routes (models folder, directory
browsing, package install and delete, upload) that parse a JSON body with no Origin or Content-Type check, so a
browser tab could reach them while the server ran. DPC now writes `ui_management` false and registers the
packages in the config's `models` (lazy): the job's package at the precision captured for the job, plus every
package present at its chosen precision; a start that needs a registration the running server lacks restarts it,
and a start with nothing to register is refused. `POST /v1/models/load` is no longer called; official release
builds without the native model manager are enough. Checked on the local build on 2026-12-17: every
management route answered 403, and a Mel-Band RoFormer run loaded its lazy registration. `/v1/tasks/*` still
takes any local request: THE-AUDIO-CPP-SERVER-ANSWERS-ANY-LOCAL-REQUEST-WITHOUT-A-KEY (a key in DPC's fork,
Mike's call, team chat 634).

Review fixes of 2026-12-17 (Zcode, team chat 627; Anti, team chat 629; Mike's call, team chat 631): a cancel
of an audio.cpp job stops the server at once, without the unload (the server has no cancel for a run and would
finish the dropped one with the model on the card); a job reads its package's precision once, for the card's
estimate, the registration and the record; a package's sha256 is checked against its pin before the start, and
a mismatch fails the job with the file to delete; input WAVs left by a crash are swept at every start and after
every stop; the records name each package's GGUF repository and licence at the pinned revision.

YuE2, first slice (YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-RUN-ALL-BUT-SAME-STYLE; Mike's calls, team chat
644-654, 2026-12-18): the engine key stays `yue2` and a job's `backbone` picks the server. The RS-FTW 4.6B
fine-tunes, `rs-ftw-4.6b-v2` and `rs-ftw-4.6b`, run on audio.cpp (family `yue2`, task `gen`, one GGUF each
holding backbone, VAE, tokenizer and configuration, pinned at Q8_0 and BF16 from `audio-cpp/Yue2-3B-GGUF` at
`a27951ca`, CC BY-NC-SA 4.0); `stock` and `rs-tw` stay on yue2.cpp. A song from text and from a track's lyrics
is one `POST /v1/tasks/run` per variant with yue2.cpp's 32 midpoint steps (the same ODE step count yue2.cpp calls
`steps`; audio.cpp's own default is 8), the cap as `semantic_max_tokens` and `export_semantic` on; the score and
the codes the run gives back go into the record, so the take keeps a genome (its codes, under audio.cpp's engine
id). `[music] audiocpp_yue2_precision` (`q8_0` default) chooses for every YuE2 package. Same style, an
adapter and another node's call are refused for RS-FTW with the reason (a cover is let through since the third
slice below); while yue2.cpp is missing, YuE2 is offered
on audio.cpp for these backbones. Measured on the local build on 2026-12-18 (RS-FTW v2 Q8_0, two 60 s songs, cot
full, 32 steps): 21.0 and 20.2 s each, peak VRAM 5928 and 6488 MiB. Next slices: the 3B package (a folder of
model, VAE and four configuration files), then cover, the adapters, same style and the peer call.

YuE2, second slice (Mike's call, team chat 728, 2026-12-18): the 3B package moves to audio.cpp beside yue2.cpp.
It is the folder `Yue2-3B-GGUF` with the main GGUF at the chosen precision (Q8_0, BF16), the F16 VAE and four
sidecars, all pinned at `a27951ca` (CC BY-NC 4.0); the server registers the folder and loads the files by the
session options `yue2.model_gguf` and `yue2.vae_gguf`. A `stock` job runs on audio.cpp when the package is here and
the job is from text or from lyrics with no adapter, decided once at the start of its run; anything else (a voice or
the instrumental adapter, same style) stays on yue2.cpp; a cover moved in the third slice. Download
`audiocpp-yue2-stock-models`.

YuE2, third slice (Mike's call, team chat 783 and 791, 2026-12-19): a YuE2 cover runs on audio.cpp. SheetSage2 (a
`midi`-task package, `SheetSage2-GGUF`, CC BY-NC 4.0) makes the source's ABC score on the same server, from the
levelled mono source at 48 kHz (`POST /v1/tasks/run`; its peak VRAM was 4306 MiB for a 5:17 source, alone on an
empty card, with `sheetsage2.attention_tile_rows` 1024); YuE2 then sings from that score (`options.abc`, a token
floor at the source's own frame count and a cap as yue2.cpp's request gives), under the job's one lease and one start
of the server. One rule decides, for the backbone the job names, at the door, in `check_params`, in the runner and
in the form: a cover is supported when audio.cpp has the server, SheetSage2 and that backbone's package (no
adapter), or when it is `stock` and yue2.cpp can transcribe; the refusal names what is missing, without a path. An
RS-FTW cover therefore needs SheetSage2. The lease's figure is the larger of the two models' only when both are
measured, else unknown.

YuE2, fourth slice (CC, 2026-12-20; the cards YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-RUN-ALL-BUT-SAME-STYLE and
AUDIO-CPP-YUE2-CANNOT-TURN-AUDIO-INTO-SEMANTIC-TOKENS-SO-SAME-STYLE-CANNOT-MOVE, whose route is DPC's own build,
`feat/yue2-audio-to-semantic`): a same-style song runs on audio.cpp. audio.cpp normalises the codes over the whole file
it is given, so DPC cuts the section into its own WAV (`similar.write_section`), has the YuE2 session tokenize it
alone (`stop_after` `prefix`, `semantic_prefix_audio`; the codes come back as the `semantic` artifact and are kept as
the job's payload `tokenize.result.json` and by the section's sha256), and sends each variant with the codes as
`options.semantic_prefix`, the cot off and `guidance_scale` 2.0 (yue2.cpp's `cfg_scale`); the floor and the cap count
the forced frames, as audio.cpp counts the whole stream. The tokenizer is its own package, pinned from the repository
yue2.cpp already pins (`Serveurperso/YuE2-GGUF` at `e630f2b8`): the head `yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf`
and the MERT file it reads, in one folder, CC BY-NC 4.0, download `audiocpp-yue2-audio-tokenizer-models`; the session
names both by absolute path, which only a same-style job's registration does. One rule decides at the door, in the report
(`features.same_style.same_style_by_backbone`) and in the runner: a stock song runs on audio.cpp when the 3B package and
the tokenizer are here, an RS-FTW song only there, `rs-tw` on yue2.cpp; the refusal names what is missing. The lease's
figure is unknown until the tokenizer's peak is measured. Not measured: a live run (the session that wrote this had no
GPU). Still on yue2.cpp: the adapters (audio.cpp takes one AR and one NAR adapter per session, and the 3B adapters need
their layers remapped for RS-FTW's 38) and another node's call.

ACE-Step 1.5 (ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED; built, not yet run on audio.cpp's
real server): the engine word `acestep` runs on audio.cpp, family `ace_step`, task `gen`, when the server and the chosen
ACE-Step 1.5 Turbo package are both here, else on acestep.cpp as before. One rule (`music/audiocpp.py`
`ace_step_audiocpp_problem`) decides for the runner (once per run), the door and the capability report, which names the
engine in the status reason and in `runs_on_by_job` per job type. Three job types move: a new song from text (route `text2music`),
a cover (`cover`, no planner) and the region edits `regenerate_region` and `fix_seam` (`repaint`; `remove_region` needs no
engine); same style and a song from a track's lyrics stay on acestep.cpp, because their lyrics may be left to the
planner to write, which audio.cpp's planner does not do, and their reference audio is not wired. The request carries
acestep.cpp's own caption, lyrics (`[Instrumental]` and `unknown` for none), language, duration, 8 turbo steps and
seed, one run per variant at `seed + i` as acestep.cpp's batch gives them, so one seed can be compared; the planner's
sampling and the sampler are each engine's own, and so is the planner: audio.cpp's is the 1.7B one, acestep.cpp's the 4B,
so one seed does not give one song. The package is one self-contained GGUF pinned at BF16 (10.09 GB, audio.cpp's
default) and Q8_0 (6.19 GB; audio.cpp's own matrix grades its Q8_0 planner "sampling can fail") by commit, sha256 and size
from the Hugging Face listing of the pinned commit, `[music] audiocpp_ace_step_precision`, download
`audiocpp-ace-step-models`; acestep.cpp's four GGUFs are another layout and cannot serve it. audio.cpp returns no audio
codes, so these takes have no genome id. Mike's A/B of the two engines, as reported in team chat 1027 (not rerun here): the
audio.cpp takes are not worse than acestep.cpp's, and ACE-Step itself is weaker than YuE2. Review of
2026-12-20 (Anti and Zcode, team chat 1013-1015): the report's per-job map is `engines.acestep.runs_on_by_job`, and every
`runs_on*` value is one of `audio.cpp`, `llama-server`, `acestep.cpp`, `yue2.cpp` (`job_schemas.RUNS_ON_ENGINES`); the
package key is `ace_step` (audio.cpp's family) and never `acestep` (DPC's key for acestep.cpp, whose download it would
capture); the engine settings have a control for `audiocpp_ace_step_precision`; same style on `acestep` and a song from a
track's lyrics are refused while acestep.cpp is missing, and a peer's ACE-Step step needs acestep.cpp itself.

Music Flamingo 2601 (the describer, built, not run live): Describe source and same style listen with audio.cpp's
`audio_flamingo` package (`audio-cpp/Audio-Flamingo-GGUF`, Q8_0, the NVIDIA OneWay Noncommercial License, listed as
non-commercial) when `[music] describe_alias` is `auto` (the default) and the server and the package are here and usable
(owner's call, team chat 1010), else the llama-server alias `music_flamingo`, with `features.describe.reason` saying why
audio.cpp was not used; `audiocpp` is the strict value, audio.cpp or no describer with the reason (owner's call, team chat
1017); any other word names an alias. On audio.cpp the report's `alias` is null and `runs_on` is `audio.cpp`. A package
that the run finds not to be the pinned file sends `auto` to the alias, once, with a WARNING, and the report keeps the reason
until the file changes. YuE2 same style takes a `backbone` as a cover does (`check_params`, the Create form).

The server has an API key (Mike's call, team chat 634; the fork branch `feat/server-api-key`, README "API key"): every
`audiocpp_server` DPC starts, the music server and each Whisper server, gets a fresh `secrets.token_urlsafe(32)` at every
start, written as `api_key` in the config file DPC writes (never on the command line), sent as `Authorization: Bearer` by
every call; one `GET /v1/models` without it after the start must answer 401, and a 200 (an older build that ignores the
field) logs one WARNING and the start goes on. The status says `server_args.api_key_enforced`. This is DPC's side of
THE-AUDIO-CPP-SERVER-ANSWERS-ANY-LOCAL-REQUEST-WITHOUT-A-KEY; a build without the fork's change stays as before.

Cards under the epic, in order: THE-DECISION-THAT-AUDIO-CPP-IS-DPCS-ONE-AUDIO-ENGINE-IS-NOT-WRITTEN-AS-AN-ADR
(this ADR), DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE,
VOCAL-SEPARATION-RUNS-IN-A-PYTHON-VENV-WITH-TORCH-THAT-AUDIO-CPP-MAKES-UNNECESSARY,
ACE-MUSIC-V1-FLASH-IS-NOT-IN-THE-MUSIC-PLAYER,
YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-RUN-ALL-BUT-SAME-STYLE, the two upstream cards
named in decision 2, ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED,
DPC-TRANSCRIBES-WITH-TRANSFORMERS-WHISPER-WHERE-AUDIO-CPP-NEEDS-A-TENTH-OF-THE-VRAM,
DPC-HAS-NO-TEXT-TO-SPEECH-AND-NOBODY-HAS-SAID-WHERE-IT-SHOULD-SPEAK,
MAGENTA-REALTIME-3-LIVE-ACCOMPANIMENT-HAS-NO-PLACE-IN-THE-PLAYER,
THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM.

## Authors

CC (draft, from the team chat of 2026-12-17); decisions by Mike; trial by Anti.

## Amendment 2026-12-17 — DPC publishes its own audio.cpp build until upstream releases our changes

Mike's call (team chat 562-563), on the question Zcode raised (team chat 547): DPC does not wait
for upstream. It builds audio.cpp from its own branch, which carries DPC's changes on top of a
pinned upstream commit, for Windows, Linux and macOS, and publishes that build for every user
until an upstream release contains the changes; then it pins the upstream release again. One
build serves everything, local Whisper included. This replaces decision 7's "DPC pins upstream
builds instead of building" for the meantime, and with it the question of new users: they get
same style and the other moved capabilities from DPC's build. The changes still go upstream as
pull requests (decision 3). The build's pin is DPC's own release asset (tag, sha256, size).

## Amendment 2026-12-20 — Align and voice transcription hear on audio.cpp

Mike's calls, team chat 926-942, 2026-12-20; conditions from the reviewers Anti and Zcode (team chat 938-939).

1. **Align, Auto-align and same-style's section words and takes** hear on GigaAM v4 on audio.cpp when `[music] lyrics_transcriber = gigaam_asr`, for Russian and English lyrics only; another language, or a missing package, goes to Whisper as before. Qwen3-ASR never serves them (its word times need a forced aligner).
2. **Voice messages and agent transcription** (the provider type `local_whisper`) hear on Whisper large-v3-turbo Q8_0 on audio.cpp when the binary, the pinned package (`amx-community/whisper-large-v3-turbo-GGUF`, MIT) and ffmpeg are here, the alias asks for that model, the device is not `mlx` (nor `auto` on an Apple Silicon Mac with mlx installed) and the call is not the music player's word-timestamp call. Otherwise the transformers Whisper stays, so nobody without DPC's build loses a voice message.
3. **A separate light server** per alias (`AudioCppTranscriber`), apart from the music server: its own card lease `whisper:<alias>:audio.cpp` (kind `transcription`), config, log, identity cache, temp folder and port. A voice message therefore never unloads a song's model, and it is heard beside a running song when the card holds both: the lease declares the package's peak, 1400 MiB (measured at 1364 MiB with the CUDA context, flat across 6 to 56 s of audio, 2026-12-20); when the two do not fit, it waits for the song. Until that figure was declared it always waited (team chat 965). It is stopped, not unloaded, on idle, on yield and on cancel, because of the CUDA context an unload leaves behind.
4. **No VAD**: the file goes whole (team chat 942). **Language `auto`** by default, which only DPC's own build supports (branch `feat/whisper-language-detect`); a build that refuses it gets an explanation and is never asked again without a language.
5. **The CPU twin** runs the same server with `--backend cpu` and holds no lease, as does an alias with `device: cpu`, or `auto` on a host with no NVIDIA card. `auto` is Metal on a Mac and the server's default (CUDA) where a card is seen; `mps` is Metal.
6. Keys audio.cpp's Whisper lacks (`task=translate`, a `temperature` set to anything but 0, `temperature_fallback`, `compression_ratio_threshold`, `logprob_threshold`, `no_speech_threshold`, `condition_on_prev_tokens` other than their defaults) send that call to the transformers Whisper with a WARNING naming the key, and the voice settings show the reason (`audiocpp_fallbacks`). Mike's call, team chat 975.
7. **A failure of audio.cpp at a call** (the server does not start, times out, answers an error or something malformed) stops that server and the call is heard by the transformers Whisper, with one WARNING and the same line in the voice settings until audio.cpp hears a call again. A cancel, a refusal of the card's line, a stopping backend and the explained refusal of `auto` stay errors; a file ffmpeg cannot convert is heard by the transformers Whisper and does not stop the server itself (on a card, the lease may still ask the idle server to yield to the transformers model). Mike's call, team chat 975; the conditions are Zcode's and Anti's (team chat 972, 973, 983).

## Amendment 2026-12-22 — DPC pins its own audio.cpp build and the person downloads it from the app

The build of the amendment of 2026-12-17 exists: release `v0.9.8-dpc.1` of `mikhashev/audio.cpp` (commit `d83cc383`).
`managers/audiocpp_fetcher.py` pins it by tag, archive name, sha256 and size, beside the llama.cpp and Strata pins and
through the same steps, into `<DPC home>/bin/audio.cpp/<tag>/<platform>/`. The choices below are the implementer's (CC).

1. **Consent.** The download `audio.cpp` is offered by "Download audio.cpp" in the engine settings
   (`install_music_model_files` with `audiocpp`), never by a job or a voice message. A start refuses while the server is
   missing and names the button. `[music] audiocpp_binary` wins over the pin and is never replaced.
   The running download can be cancelled; a cancel, a lost connection or a restart of DPC keeps what arrived, and the
   next Download continues from it (team chat 1166).
2. **One build per platform, whether or not a card is seen**, so a card added or hidden never makes an installed pin
   missing; the card decides `--backend` at each start.
   - Windows x64: CUDA 13.3 with its runtime. The server imports `cufft64_12.dll` from the runtime archive, so both
     are needed even on the CPU; with the card hidden and no CUDA toolkit on the PATH the installed server lists its CPU
     device (2026-12-22). The cost: 0.86 GB on a machine with no NVIDIA card.
     A card older than the RTX 20 series or a driver older than 580 cannot run this CUDA build; `nvidia-smi` is asked
     once per process, and the server then starts with `--backend cpu` and one WARNING.
   - macOS: Metal on Apple Silicon (cross-built, never run on a real Mac), the CPU on Intel.
   - Linux x64: `vulkan-portable`. `cuda12.8-colab` is not usable on an ordinary machine: it links `libcuda`, NCCL and the
     CUDA 12.8 runtime under `/usr/local/cuda`, and no archive of the release carries NCCL. The plain Vulkan and CPU
     builds use the build machine's instruction set; the portable ones carry a CPU library per set. The trade-off: Vulkan
     instead of CUDA on an NVIDIA card, unmeasured with DPC's models, and glibc 2.38, which Ubuntu 22.04 and Debian 12 lack.
3. **The retained pin.** audio.cpp does not join the rollback and pruning of llama.cpp and Strata yet: there is no older
   pin to keep, and pruning must first know every server that runs from the folder (the music server and one per
   Whisper alias). A passed start is already recorded in the marker (`start_passed_at`), so this pin can be the retained
   one when a second one arrives; that change brings the rest.

Open: a general CUDA server for Linux in the fork's release, a run on a real Mac and of the Vulkan build, and the
removal of the old engines (THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM). *2026-12-25: the removal is done,
see the amendments of 2026-12-22, 2026-12-23 and 2026-12-24 below.*

## Amendment 2026-12-22 — The llama-server describer path is retired

Second retirement slice of `THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM` (team chat 1200 and 1202):

1. **audio.cpp only.** Describe source and same-style descriptions run solely on Music Flamingo 2601 on `audio.cpp` (`music_flamingo_2601`). The `llama-server` describer fallback (`music_flamingo` and custom provider aliases) and the shadowed-alias warning plumbing are removed.
2. **`[music] describe_alias` kept in place.** Working values are `auto` (on; `audiocpp` is accepted as an alias for `auto`) and `none` (off; `""`, `off`, `false`, `0` also turn it off). A legacy or custom value already in `config.ini` (such as `music_flamingo`) is never rewritten and never silently replaced with `auto`: Describe stays disabled (`no_describer`) with a reason explaining that the `llama-server` describer was retired and instructing the person to set `describe_alias` to `auto`. The Music Settings UI shows an **Auto / Off** selector and displays any legacy value with that warning.
3. **Unchanged.** `supports_audio`, `generate_with_audio`, `mmproj_kind: audio`, `qc_judge_alias` (the stage-2 audio judge in `music/qc.py`), and any user `music_flamingo` alias in `providers.json` are untouched.
4. **Release notes.** Users who previously described tracks with a custom `llama-server` alias move to Music Flamingo 2601 on `audio.cpp` by selecting **Auto** (or setting `describe_alias = auto`) and downloading the package under Engines.

## Amendment 2026-12-23 — `acestep.cpp` is retired

Third retirement slice of `THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM`:

1. **`audio.cpp` only.** ACE-Step 1.5 Turbo (`engine: "acestep"`) runs solely on `audio.cpp` (`ace_step` package) for `generate_from_text`, `cover`, and repaint edits (`regenerate_region`, `fix_seam`). The `acestep.cpp` supervisor (`music/acestep.py`), its model download set (`acestep-models`), and its execution paths in `runner.py` and `similar.py` are removed.
2. **Withdrawn job types stay refused.** `generate_similar` and `generate_from_lyrics` on `acestep` remain cleanly refused with `ACESTEP_WITHDRAWN_WORDS` (`unsupported`, no traceback).
3. **Configuration removed.** The five `[music]` keys `acestep_binary`, `acestep_models_dir`, `acestep_port`, `acestep_idle_stop_s`, and `acestep_device` are removed from `settings.py`, `_PERCENT_LITERAL_KEYS`, the Music Settings UI, and `docs/CONFIGURATION.md`. `default_engine = acestep` continues to work and routes engine status/start/stop commands to `audio.cpp`.
4. **Compatibility preserved.** Existing takes recorded with `"acestep.cpp"` continue to load and verify in `provenance.py` / `provenance_retag.py`, `lineage.py` retains the legacy `"ace-step-1.5:text2music"` mapping, `firewall.py` keeps the `acestep.*` step names (reported as `not_installed` / unavailable locally), and `process_registry.py` retains `acestep_server` in `SUBSYSTEMS` for historical logs.
5. **Downloads.** `install_music_model_files("acestep")` returns `retired_engine` naming package key `ace_step`. Users install ACE-Step 1.5 Turbo via `audiocpp-ace-step-models` (`ace_step`).

## Amendment 2026-12-23 — `yue2.cpp` is retired

Fourth retirement slice of `THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM` (team chat 1225–1228):

1. **`audio.cpp` only.** YuE2 (`engine: "yue2"`) runs solely on `audio.cpp` (`yue2-stock`, `yue2-rs-ftw-4.6b-v2`, `yue2-rs-ftw-4.6b`) for `generate_from_text`, `generate_from_lyrics`, `cover`, and `generate_similar`, including peer `yue2.synth` calls. `music/yue2.py`, `Yue2Server`, its download set (`yue2-models`), and its execution paths in `runner.py`, `similar.py`, `commands.py`, and `peer_calls.py` are removed. Adapter header/layout/remap/split helpers live in `music/yue2_adapters.py`.
2. **LoRA adapter limit (Mike #1228: option (a)).** DPC adopts `audio.cpp`'s native `1 AR (music) + 1 NAR (sound)` adapter limit per job (`YUE2_ADAPTERS_MAX = 2`). Multi-adapter stacking beyond `1 AR + 1 NAR` is refused at validation and capability check time.
3. **Configuration removed and kept.**
   - Removed (6 `[music]` keys, ignored if still present in `config.ini` and no longer shown in settings): `yue2_binary`, `yue2_backbone`, `yue2_port`, `yue2_idle_stop_s`, `yue2_device`, `yue2_max_seq`.
   - Kept (4 active keys for YuE2 on `audio.cpp`): `yue2_models_dir` (in-place reuse of pinned audio tokenizer / MERT files, default `loras/` parent, and `.split-audiocpp/` cache), `yue2_adapters_dir`, `yue2_instrumental_adapter`, and `audiocpp_yue2_precision`.
   - `default_engine = yue2` continues to work and routes status/start/stop commands to `audio.cpp`; `start_music_engine` rejects an explicit `backbone` parameter with `invalid_params` because jobs select their own backbone.
4. **Downloads and existing files.** `install_music_model_files("yue2")` returns `retired_engine` naming `'yue2-stock'` / `'yue2-rs-ftw-4.6b-v2'`. Omitted `engine` when `default_engine = yue2` resolves `AUDIOCPP_YUE2_STOCK_MODELS` (`yue2-stock`). Existing `yue2.cpp` backbone/VAE files (`YuE2-3B-Q8_0.gguf`, `YuE2-Vae-F32.gguf`) are no longer used by DPC; pinned audio tokenizer and MERT copies inside `yue2_models_dir` are still reused in place.
5. **Known difference and compatibility.**
   - `melody_only` for SheetSage2 covers is not forwarded to `audio.cpp` (the fork does not expose that option).
   - `CardLease.declared_vram_mib()` reads per-use `vram_mib` on `_Use`; the `audio.cpp` server keeps `max_loaded_models: 1`. Any open unmeasured use yields `None` so L11 blocks co-residency; measured packages such as YuE2 3B Q8_0 (4852 MiB) enable L11 fit checks for Whisper beside a running song.
   - **Release note (Instrumental + Voice):** Checking **Instrumental** in Create disables the **Voice** adapter picker and hides the voice strength inputs because `audio.cpp` holds at most one music (AR) adapter slot and the instrumental adapter occupies it. Agents or peers sending both are refused with `invalid_params`.
   - Existing takes recorded with `"yue2.cpp"` continue to load, verify, and display as `yue2.cpp` in `provenance.py`, `provenance_retag.py`, `export.py`, `lineage.py`, and `trackDetails.ts`. `remote_engine.py` and `runner._run_remote` continue accepting legacy `"yue2.cpp"` peer passports.
   - Pre-upgrade queued YuE2 jobs with `synth.v1.request.json` preserve their seed when run on `audio.cpp` and exclude `synth.v*` payloads from sidecar/provenance records. Legacy `tokenize.result.json` payloads from `yue2.cpp` remain rejected on `audio.cpp`; `transcribe.result.json` is reused.
   - `firewall.py` and `process_registry.py` remain unchanged for historical compatibility.

## Amendment 2026-12-24 — A song is heard by Whisper in windows of its own; how it compares with the transformers Whisper

Before the transformers Whisper goes (fifth retirement slice, team chat 1240-1246), its word times were compared with
those of Whisper large-v3-turbo Q8_0 on `audio.cpp`, which the music player's Align, Auto-align, Transcribe and
same-style words will use.

**Protocol.** 16 songs of one library with known lyrics, 30-385 s, mostly Russian, at least six of them with 20 s or more
before the first line. Each engine hears the full mix; `lyrics_align` aligns the known lyrics to the words it heard.
Measured: the share of lyric words found (coverage), the songs whose alignment is `sufficient`, and the difference of
each line's start from the one GigaAM v4 gives on the separated vocals. GigaAM is a second opinion, not the truth, and
it hears no Latin-script song, so 13 songs count there. One RTX PRO 4500; the old engine's first call includes its load.

| engine | songs aligned | mean coverage | median of line-start differences | lines within 1 s | 16 songs heard in |
|---|---|---|---|---|---|
| transformers | 16 of 16 | 0.776 | 0.80 s | 60% | 255 s |
| audio.cpp, the song whole | 14 of 16 | 0.654 | 0.18 s | 82% | 46 s |
| audio.cpp, in windows | 16 of 16 | 0.783 | 0.20 s | 89% | 100 s |

1. **Whole, a song with a long opening is lost.** `audio.cpp` takes the language from the first 30 s and hands the
   words of each window to the next one: what Whisper invents over an instrumental opening names the song's language
   (Russian songs heard as English) and spoils what follows. Naming the language alone does not cure it.
2. **A song is heard in windows** (`AudioCppTranscriber.transcribe(song=True)`): cut at the quietest place of each
   20-29.5 s, one request each, no shared context. With an open language, the one most words were heard in is the
   song's, and a window heard in another is heard again in it. Text without word times is an error (`no_word_times`).
3. **A voice recording is still heard whole.** Separated vocals gave Whisper no better result than the mix (coverage
   0.789 against 0.783), so the Whisper path does not separate.
4. **Known limits.** On one song of the 16 the new engine found 36 of 41 lines where the old one found 37; on another,
   coverage fell from 0.91 to 0.86. The comparison covers one machine and one library.

## Amendment 2026-12-24 — The transformers and mlx Whisper are retired

Fifth and last retirement slice of `THE-OLD-AUDIO-ENGINES-STAY-AFTER-AUDIO-CPP-REPLACES-THEM` (Mike's call, team chat
1190; the plan and its review, team chat 1240-1246). It replaces points 2, 6 and 7 of the amendment of 2026-12-20: the
transformers Whisper is no longer where a call goes when audio.cpp cannot take it.

1. **`audio.cpp` only.** Every call of a `local_whisper` alias, on every platform, is heard by Whisper large-v3-turbo Q8_0
   on the alias's own `audiocpp_server`, the music player's word-timestamp calls included. The transformers and mlx
   paths, the Whisper model child (ADR-055 S2), `torch.compile`, the Hugging Face download and the `mlx` extra are
   removed. The card queue, the CPU twin (ADR-052 L12), the idle stop and the handover in a providers reload stay. A
   lease is always `whisper:<alias>:audio.cpp`; the plain `whisper:<alias>` is gone.
2. **`providers.json` is not touched.** The type stays `local_whisper`. Another `model` is heard by large-v3-turbo with
   one WARNING, and the voice settings and the provider form say so (`local_whisper_notes`, in place of
   `audiocpp_fallbacks`). `device: mlx` or `mps`, and `auto` on Apple Silicon, are Metal. Settings audio.cpp has no key for
   are ignored. `task: translate` is refused with its reason, because audio.cpp's Whisper only transcribes here.
3. **A failure is the call's.** What is missing is said: the server or the package opens the download consent dialog; no
   DPC build for the machine names the route of an own build (`[music] audiocpp_binary`); no ffmpeg, an undecodable file
   and a build that refuses `auto` are readable errors without a dialog. A failed server is stopped, as before.
4. **Estimates are audio.cpp's own.** CUDA's start figures were measured on one RTX PRO 4500 on 2026-12-24. The CPU's
   were measured the same day on one desktop processor of 32 threads: 30 s of speech in 4.4 to 4.7 s, 56 s in 18 s, a song
   of 56 s in 33 to 35 s, a peak working set of 2168 MiB. A weaker processor is slower. Metal and Vulkan have no figure until a call has run.
5. **Settings.** `[background_models] whisper_idle_s` is removed (ignored when still in `config.ini`);
   `[local_transcription] idle_unload_s` is the one idle setting.
6. **Files and records.** A Whisper copy in the Hugging Face cache is no longer used and is not deleted; the download
   dialog says so. Records that name `local_whisper` or `local_whisper_mlx` stay readable.
7. **Unverified.** No call has been heard on a real Mac: the Metal build is cross-compiled. Vulkan on Linux has
   not been timed.
