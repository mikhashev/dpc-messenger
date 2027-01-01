# DPC Agent — Making Music with the Music Player Tools

How an embedded DPC agent makes, changes and describes music through the `music_*` tools,
and what the person (the owner) does at each step. The primary reader is the agent itself:
read this before you propose a job. Every limit and message below was read in
`dpc-client/core/dpc_client_core/dpc_agent/tools/music.py` and the `music/` package unless a
line says otherwise.

---

## What the Music Player Is

The Music Player is a floating DPC window (the "Music Player" button beside AGENTS MAP in
the Chats panel) over **one core music service** ([ADR-051](../decisions/051-the-music-player-is-a-dpc-window-over-one-core-music-service.md)).
The window and your tools call the same service, so a job you propose shows up in the
person's window, and a track the person has in the library is a track you can name.

Three engines make songs, all started and stopped by DPC on the one GPU card:

| Engine | Job-param word | Used for |
|---|---|---|
| YuE2 | `yue2` | Songs from text: the default engine. Also same style, cover and a song from a track's lyrics. Runs solely on audio.cpp (`yue2.cpp` is retired, ADR-058; see "YuE2's model") |
| ACE-Step | `acestep` | Songs from text when asked, covers and region repaints (`regenerate_region`, `fix_seam`). Runs solely on audio.cpp (ACE-Step 1.5 Turbo); `acestep.cpp` is retired (ADR-058). Not offered for same style or a song from a track's lyrics: DPC refuses those on `acestep`, and YuE2 makes them |
| ACE Music V1 Flash on audio.cpp | `acemusic` | Songs from text when asked, only those (no same style, cover or lyrics song yet); offered when the audio.cpp server and its ACE Music package are installed. Its licence asks for the credit "ACE Music" (https://acemusic.ai) wherever its music is made or played: name it when you tell the person about such a song |

What the person sees: a **library** of tracks (watched folders, generated songs, playlists),
a **Create** view for a song from their own text, an **A/B review** of a job's takes where
they press **Keep** or **Discard**, region and point **comments** on a track, and a lyrics
panel. A job makes one or more **takes** (up to 4 per job, 2 by default); a take is one
audio file with its own id.

You never write audio. You propose a job, the person approves it, the service runs it, and
you read the result.

---

## Turning the Tools On

All thirteen `music_*` tools are opt-in: each has `default_enabled=False`
([CONFIGURATION.md](../CONFIGURATION.md#agent-tools-default_enabled-is-required-s148)).
The owner switches them on per agent in the **Agent Permissions** panel (Firewall Rules,
Agent tab), category **Music Tools (generate and play music)**, or by listing the tools under
that agent's profile in `~/.dpc/privacy_rules.json` (see
[DPC_AGENT_GUIDE.md](DPC_AGENT_GUIDE.md#tool-access-control)). The same category lists
`chat_post_file`, which is not one of the thirteen (see "What Is Not Possible Yet").

If `music_capabilities` is not in your tool list, the tools are off for you: say so and
tell the owner where to switch them on. Do not look for a workaround.

`schedule_task` comes with the music tools for one purpose only. If it is not granted to you
otherwise, the single call open to you is a `check_back` that names your own unfinished music
job (see step 5).

Who asked matters ([ADR-053](../decisions/053-who-asked-decides-what-an-agent-may-do.md)).
When the owner asked for the turn, the tools run as switched on. When anyone else asked, every
call first shows the owner an approval card, and 60 s without an answer is a refusal. In such a
turn, and in any group with another person's node in it, you see only the jobs, takes and
tracks **you** made in **this chat**; the owner's library and playlists are closed to you.

---

## The Thirteen Tools

| Tool | Takes | Returns |
|---|---|---|
| `music_capabilities` | nothing | JSON: default engine, each engine's state and limits, job types, edit actions, song-job limits |
| `music_propose_job` | `type`, `params`, optional `idempotency_key`, optional `request` {title, text, asked, changes} | The job id and state once the person approved; or why nothing was made |
| `music_check` | `job_id` | One look: state, progress, what holds the card, the takes when done |
| `music_wait` | `job_id`, optional `timeout` (default 600 s, at most 900 s) | The same report, after waiting for the job to finish |
| `music_cancel_job` | `job_id`, optional `reason` | The job's new state. Only your own job, made in this chat |
| `music_list_takes` | `job_id` | Each take: id, variant, length, loudness (LUFS), QA verdict, library track, file; for a job made from a library track, first the source track's loudness and true peak, and each take's difference from it in LU |
| `music_list_library` | optional `query`, `limit` (default 50, at most 200) | JSON: tracks (id, title, artist, album, length, origin) and the person's playlists |
| `music_get_lyrics` | `track_id` | The track's stored or local lyrics, one line per row, with source and language; a synced line starts with its `[mm:ss]`, and lines squeezed into the take's last second are flagged `<- not sung` |
| `music_prepare_lyrics` | `lyrics`, optional `engine` (`yue2` by default) | JSON on a text you are about to send: marks against the Russian stress dictionary, homographs with their readings, words the dictionary lacks, lines off the meter, and `marked_lyrics` with the sure marks added. Reads only, no GPU |
| `music_describe_track` | `track_id` / `take_id`, or `track_ids` / `take_ids` (at most 20), `refresh` | What it sounds like: vocals, genre, instruments, mood, BPM, key, style |
| `music_playlist_add` | `playlist_id`, `track_ids` and/or `take_id` | How many tracks were added to the end of the playlist |
| `music_inspect_track` | `track_id` or `take_id`, optional `start_s`, `end_s` | In numbers, what the spectrogram shows: clipped places, the top end, silences and dropouts; the loudness of the whole file; a take's QA verdict. No GPU |
| `music_get_lineage` | `track_id` or `take_id` | Its parents and children (which take was made from which), each with its job's type and date, decision and QA verdict |

---

## The Flow, Step by Step

### 1. Check what is possible

Call `music_capabilities` first. Read `default_engine`, each engine's `state`
(`not_installed`, `stopped`, `starting`, `running`, `error`) and its `reason`, and the limits.
`stopped` is fine: DPC starts the engine when a job runs. `not_installed` names what is
missing; do not propose a job for that engine (see "Errors").

The same report says which program will run a job. For ACE-Step, `engines.acestep.runs_on_by_job`
gives, per job type, `{engine, reason}` with `engine` `audio.cpp` and the reason
(the package is here, or what is missing); `engine` is null for same style and a
song from a track's lyrics, which ACE-Step no longer makes, and the reason says so. For YuE2,
`engines.yue2.runs_on_by_job` gives the same per job type for the stock backbone with no adapter,
`runs_on_by_backbone` for a song from text on each backbone, and `runs_on_with_adapter` for one
with an adapter; `engine` is `audio.cpp`. For the describer,
`features.describe.runs_on` is `audio.cpp`.

### 2. Propose ONE job

`music_propose_job` makes one job per call. The `type` decides what `params` holds, and it is
required: an argument beside `params`, never inside it (a call without it, or with a `type` key in
`params`, is refused and nothing is asked).

| `type` | Makes | Key params |
|---|---|---|
| `generate_from_text` | A new song | `style` (required), `lyrics` (with `[verse]` / `[chorus]` tags; `null` for an instrumental), `variants` 1-4, `duration_s`, `engine`, `seed`, `vocal_language`; on `yue2` also `backbone`, `cot`, `adapters` (below); on `acemusic` the style and lyrics together are at most 4096 characters |
| `edit` | Takes that change one region of a library track | `track_id`, `action`, `region` {`t_start`, `t_end`} in seconds, `text` (what is wrong there) |
| `generate_similar` | A new song in the style of a library track (YuE2 only) | `track_id`, `caption`, `keep`, `lyrics_mode`; on `yue2` also `source_section`, `keep_from_source`, `section_words_first` (true by default: the words the lyrics transcriber hears in the section, Whisper unless `[music] lyrics_transcriber` is `gigaam_asr`, are sung before the lyrics; each take is cut where the lyrics' first line begins and the takes are ranked by how many of their words are heard) |
| `cover` | Same melody, new arrangement | `track_id`, `caption` (the target style, required), `lyrics_mode`, `engine` (`yue2` by default, or `acestep`); on `yue2` also `backbone`, `cot`, `vocal_only`, `vocal_notes`; on `acestep` `cover_strength` (see "Cover params") |
| `generate_from_lyrics` | A new song from a track's lyrics (YuE2 only) | `track_id`, `caption` |
| `separate_vocals` | Vocal and accompaniment FLAC stems of a local track (Mel-Band RoFormer on audio.cpp; without the server, its package or ffmpeg the job is `unsupported`, and `job_types.separate_vocals` in `music_capabilities` says why) | `track_id` (required, local library track id; no `variants`) |

Limits worth knowing before you ask:

- **Duration.** For `yue2`, `duration_s` is a cap, not a length: the model sings until the text
  ends or the cap comes, whichever is first. 30 to 360 s, default 180. For `acestep` and
  `acemusic`, 10 to 600 s, default 120 (there it is the length asked for, and there is no cap to
  run into).
  **A cap below what the text needs cuts the song**: the lines past it are never sung, and the
  bridge, the last chorus and the outro are the ones lost. `music_capabilities` gives
  `short_cap_estimate` (`intro_s` plus `seconds_per_line` for each sung line, tags and blank
  lines not counted; a rough figure that may run long) with a `meaning` text beside it: it says
  how long the text needs, it is not a minimum number of lines. Three places tell you:
  `music_propose_job` answers with a warning when the lyrics need more than `duration_s` (the
  estimate, the cap, that the lines past it are not sung and the cap that would fit; it warns
  and still makes the job, cancel it with `music_cancel_job` to change the cap); the take's QC
  line says `the take reached the N s cap ... the end of the lyrics may not be sung` when a take
  ends within a second of its cap (advisory, the take still passes), and once the lyrics are
  aligned it names the first line not sung; and `music_get_lyrics` gives each synced line its
  `[mm:ss]` start and marks the lines squeezed into the take's last second as `<- not sung`. A
  higher cap costs nothing when the text is shorter: the song ends when the text does, so give a
  long text the cap it needs, up to 360 s, rather than the default.
- **Takes.** `variants` is 1 to 4, default 2. YuE2's expected time is multiplied by it.
- **YuE2's model.** `backbone` picks the YuE2 weights: `stock` by default, or another name
  `music_capabilities` lists under `engines.yue2.backbones` with `present: true` (`rs-ftw-4.6b-v2`
  and `rs-ftw-4.6b`, the larger RS-FTW fine-tunes, CC BY-NC-SA 4.0; `rs-tw` is retired for new jobs,
  though stored records keep it and its `cc-by-nc-sa-4.0` licence). Every YuE2 backbone runs on
  audio.cpp (`yue2.cpp` is retired, ADR-058). On audio.cpp a cover also needs the SheetSage2 package
  (the score) and same style the audio tokenizer's package; a missing package is refused. `cot` is
  `full` (default), `melody` or `off`. `adapters` (on `stock` only) is a list of at most 2
  `{name, music, sound}` (1 AR/music + 1 NAR/sound per job, matching audio.cpp's native limit),
  names from `engines.yue2.adapters`;
  a voice adapter is for local listening only (its note says so). An instrumental on `stock` takes
  the instrumental adapter by rule, and that adapter fills the music slot: an instrumental that also
  names a voice adapter is refused with `invalid_params` (`adapters`), so leave the voice out. A backbone whose file is missing, or an adapter the folder
  does not hold, is refused before the person is asked. None of the three exist on `acestep`.
- **Edit actions.** `regenerate_region` and `fix_seam` repaint the region on the GPU, on
  audio.cpp's ACE-Step 1.5 Turbo, and make
  2 takes. `remove_region` fades the region to silence in DPC's own code,
  makes 1 take and uses no GPU. A region is at most **30 s** and at least 50 ms, and must lie
  inside the track. The track is never changed: every take is a new file. You cannot ask for
  `cut_with_shift` (a removal that shortens the track); that is the person's word only.
- **Song jobs.** `lyrics_mode` is `none`, `new` or `reuse` (`reuse` fills the track's stored
  lyrics). A cover needs `caption`; on YuE2 it also needs lyrics, and it is as long as its
  source. `music_capabilities` has the exact limits under `song_jobs` and `song_limits`.
- **Cover params.** On `yue2`, `cot` is `melody` (default) or `full`. `vocal_notes` says where the
  sung line of the score comes from: `sheetsage2` (default), SheetSage2's own score, or `rosvot`,
  ROSVOT's notes of the separated vocal, which also needs the Mel-Band RoFormer and ROSVOT packages
  and is refused without them. `vocal_only: true` keeps only the Vocal voice of the score, and only
  with `cot` `melody`. `lyrics_times` (when each line starts in the source) is DPC's to fill from the
  track's synced lyrics: leave it out, a value you send is dropped. On `acestep`, `cover_strength`
  is 0 to 1 (default 1). Each is refused on the other engine.
- **Web tracks.** A track that exists only on a web source cannot be edited or used as audio
  yet.

Core checks everything it would refuse **before** the person is asked. A request that fails
those checks returns a refusal and shows no card. Fix the params and propose again.

### 3. The approval card

If the checks pass, the person gets one card (the asker mechanism of ADR-053, through
`schedule_task`'s approval machinery). It reads like: `Run a music job on the GPU:
generate_from_text, "slow ambient piano", 2 takes, instrumental, 180 s long, yue2, up to
N s on the GPU`, with the GPU cost line and who asked. For an edit it names the action and
the region; for a song job it names the source track, the mode and the engine. YuE2's time
reads "up to" because it is an estimate capped by the duration.

You wait up to 60 s. The answer comes back as one of:

- `Proposed (approved by the person).` followed by the job id, its state and the expected time;
- `The music job was not proposed: the user declined. No job was made.`;
- `The music job was not proposed: nobody answered within 60s. No job was made.`;
- `The music job was not proposed: the turn was stopped ...` (Stop withdraws the card, and a
  "yes" that arrives after Stop makes no job).

A refusal is the person's answer. Do not propose the same job again unprompted.

### 4. The job waits for the card

The GPU is one card shared with local models. A job is `queued` while something else holds it;
it moves to `running` when its engine gets the card (ADR-052, the card lease and its queue).
`music_check` while it waits says, for example:

```
job job_0123456789abcdef: queued
reason: waiting for the card: <alias> holds it
waiting for the card, held by: <alias> (<engine>)
```

`running` adds `progress: N%`. The job states are `queued`, `running`, `review` (takes are
ready, the person decides), then `accepted`, `rejected`, `failed`, `cancelled` or
`unsupported`. A job never goes back to an earlier state.

### 5. `music_wait` or `check_back`

`music_wait` polls every 2 s and returns the same report when the job is in `review` or ends.
A turn has **900 s of `music_wait` in all**; after that it is refused for the rest of the turn
(`music_wait refused: this turn has used its wait budget ...`). It also ends when the person
presses Stop.

There is one case where you must not wait. If you run on a **local model**, your own turn
holds the card, and the job cannot start until the turn ends. `music_propose_job` then ends its
answer that says to end the turn now (the job starts only when it ends) and to schedule a
`check_back`, and `music_wait` answers at once with "queued; it
starts after this turn ends". Do not poll. Schedule a return instead:

```
schedule_task  task_type: "check_back"
               task_data: {"music_job_id": "job_0123456789abcdef"}
```

A `check_back` that names your own queued or running job asks no approval. Core sets the delay
(the expected time plus 25 s, or 180 s plus 25 s when the time is not known) and the wake
text; yours are not used. When it wakes you, call `music_check`, then `music_list_takes`.
On a cloud model your turn holds no card, so `music_wait` works normally.

### 6. Read the takes

When the job is in `review`, `music_list_takes` (or the report of `music_check` /
`music_wait`) gives one line per take:

```
take tak_89abcdef01234567, variant 1, 118.4 s of audio, -14.8 LUFS, QA passed, library track trk_..., decision pending, file ...
```

`QA passed`, `QA failed: clipping` (the failed gates), or `QA not measured` is a stage-1
check of length, clipping, true peak and silence. It is advice and never rejects a take. The
loudness figures let you compare takes fairly. Say what you found; do not claim a take is
good because QA passed, since QA does not judge the music.

For a job made from a library track (an edit, same style, a cover, a song from its lyrics),
the list opens with that **source track**, the one the A/B review plays as "Source":

```
source track trk_...: -11.4 LUFS integrated, true peak -0.4 dBTP (cached); "LU vs the source" below is a take's LUFS minus this (+ is louder).
take tak_..., variant 1, 118.4 s of audio, -9.0 LUFS, +2.4 LU vs the source, QA passed, ...
```

The source is measured once with the same ebur128 and cached by its content hash; the first
measurement of a long track may take longer than the list waits (15 s), and the line then says
so: list the takes again. A source that cannot be measured is said, and no take is compared.

### 6a. Inspecting a take

`music_inspect_track` reads, in numbers, what the person sees in the player's spectrogram (S)
under the waveform, for a take (`take_id`, also an unpromoted one) or a library track
(`track_id`), whole or a range (`start_s`, `end_s`). It runs on the CPU only; the first call on
a file decodes it, later ones read the cached grid.

```
take tak_..., whole file (0.00–12.00 s; spectrogram cached: yes)
loudness (ebur128, of the whole take): -9.8 LUFS integrated, true peak 0.6 dBTP, LRA 4.1 LU (take record)
stage-1 QA (whole take): QA failed: clipping, true_peak
clipped: 1731 samples at 0.999 of full scale or above, in 2 place(s) (span, samples): 3.00–3.10 s (1027), 7.50–7.56 s (548) (at most 255 counted per 20 ms, so a place's count is a lower bound)
top end: the spectrum is effectively empty above 16.1 kHz (rule: the top edge of the highest 86 Hz band that reaches -90 dBFS in at least 10% of the columns with sound)
silences (every 86 Hz band below -70 dBFS for at least 0.5 s): 10.82–12.00 s (end)
dropouts (every 86 Hz band below -70 dBFS for 60 ms to 0.5 s inside the sound): 6.02–6.08 s
```

Each number comes with the rule that made it. Adjacent clipped 20 ms columns are one place; ten
places are listed and the rest counted. A top end well under 20 kHz is the kind of cut an
encoder or an engine leaves; "no cut" means content reaches the top of the analysed band. The
loudness is always of the whole file, also for a range, and the line says so. What cannot be
read (no ffmpeg, no file) is said as such, never filled in. It is a measurement, not a verdict:
say what you found and let the person listen.

### 7. The person decides

Keep and Discard are the person's. In the window the takes open in the **A/B review**: A, B
(C, D with more takes) play level-matched on one transport, and each take has **Keep** or
**Discard**. Keep marks the take as theirs and it stays in the library under Generated.
Discard needs a reason, hides the take and leaves the file on disk. **Agents have no tool
to keep, discard, reject or export a take.** Tell the person the takes are ready and where
(the Music Player, the job's review); do not wait for a decision you cannot read as an action.
`decision pending` in a take line, and later `accepted` or `rejected`, is how you see it.

### 8. Which take came from which

`music_get_lineage` gives the parents and children of one take or library track, from the
same graph the player's **Evolution** view draws:

```
lineage of take tak_..., "song v1", library track trk_..., decision pending, QA passed
parents:
- take tak_..., "song v1", library track trk_..., decision keep, QA passed; made by job job_... (edit, regenerate_region, 2026-11-25 12:00): regenerate_region 20–30 s
children:
- none
```

A take of a song from text has no parent ("made from text by job ..."); an imported track is
a root, and its children are the takes of the jobs made from it. In a turn someone other than
the owner asked for, or a multi-node group, a parent or child from another chat is named
without its id ("a take outside this chat"), and no discard reason is shown.

### 9. Add to a playlist

`music_playlist_add` appends tracks to one of **the person's** playlists. Take the playlist id
from `music_list_library`. A `take_id` works once that take is in the library (its line shows
`library track trk_...`). It is closed to you in a turn someone other than the owner asked for,
and in a multi-node group, because playlists belong to the owner's personal library.

---

## Worked Examples

**A song from text, owner asked.** The owner says "make me a calm instrumental piano piece".

1. `music_capabilities` shows `yue2` `stopped` (fine) and no problem.
2. `music_propose_job` with `type: "generate_from_text"`, `params: {"style": "calm solo
   piano, slow tempo, warm", "lyrics": null, "variants": 2, "duration_s": 120}`,
   `request: {"title": "Calm piano"}`. The card appears; the owner approves.
3. The answer is `Proposed ...` with `job job_...: queued`. If you run on a local model, it
   adds the check_back hint: schedule a `check_back` with `music_job_id`, and tell the owner
   the job is queued and you will look again. On a cloud model, `music_wait` does the same.
4. When the wake text arrives: `music_check` shows `review`; `music_list_takes` shows two
   takes. You report both, their lengths and QA, and say the owner can compare and Keep one in
   the Music Player.

**Fix a bad region.** "The vocal cracks at 1:12 in my track."

1. `music_list_library` with `query` finds the track and its `id`.
2. `music_propose_job` with `type: "edit"`, `params: {"track_id": "trk_...", "action":
   "regenerate_region", "region": {"t_start": 70, "t_end": 76}, "text": "the vocal cracks;
   keep the same line, clean"}`. The card names `regenerate 1:10.0-1:16.0`, 2 takes,
   ACE-Step 1.5 repaint on audio.cpp. A region
   over 30 s is refused before the card.
3. The two takes are new files beside the original. Say so: the original is untouched.

**A cover.** `music_list_library` for the source; `music_propose_job` with `type: "cover"`,
`params: {"track_id": "trk_...", "caption": "lo-fi acoustic, slower", "lyrics_mode":
"reuse"}`. Leave `lyrics` out under `reuse`: the track's stored lyrics are used.

---

## Lyrics and the Vocal Language

`music_get_lyrics` returns what DPC has stored or can read locally for a library track: a
saved or hand-edited lyric, a `.lrc` sidecar, embedded tags, or a cached LRCLIB result. It
**never sends a request to the internet** and never transcribes. If there is none you get
`track <id> has no lyrics.`

Synced lyrics come with the `[mm:ss]` each line starts at. A take that stopped at its cap leaves
its last lines with no voice, and the alignment spreads them over the last second: those lines
are marked `<- not sung`, with a note naming the first one.

### Check the stress of a Russian text first

Before a Russian vocal job on `yue2` (a song from text, or `generate_similar` with your own `lyrics`),
call `music_prepare_lyrics` with the whole text. Do not mark stresses by hand from memory, and do not
import `lyrics_prep` in a script: called without a dictionary it answers `not_given`, which says
nothing about whether one is installed.

1. Read `dictionary.state`. `ok`: go on. `missing` or `error`: the stress was not looked up; tell the
   person, and send the text without marks of your own.
2. `marks_against_the_dictionary`: each mark you wrote that the dictionary contradicts, with the
   form it has. Correct it. It is a question, not an order: the dictionary can lack a right form (утра́
   after a numeral), so keep a mark only when you can say why.
3. `ambiguous`: a word with several readings gets no mark. Write the mark of the reading the line
   means (U+0301 right after the vowel), or ask the person.
4. `unusable_marks`: a mark on a consonant, doubled, or beside ё. Remove it.
5. After a correction call the tool again, and send its `marked_lyrics`, or your own text when
   `marks_added` is 0.

The tool never changes a mark of yours. Only `yue2` reads the marks: for `acestep` and `acemusic` no
marked text is given. Whether a mark changes what is sung is not established, so do not promise it. A
cover takes the track's stored lyrics as they are, so there is nothing to mark there.

### The vocal language

For ACE-Step 1.5 (`acestep` on `audio.cpp`) and ACE Music (`acemusic`) the language of sung lyrics is a param, `vocal_language` (a code such as `en`
or `ru`; a code DPC does not know is refused with the list of accepted ones). Since commit
`0b3d8633` DPC tells ACE-Step the language instead of letting its model guess:

- Left out, DPC reads it from the lyrics text, and names none when it cannot tell.
- With no text to read it from (`lyrics_mode: "new"` and no lyrics, where the engine writes
  them), **ask the person which language they want before you propose.** Left out there, DPC
  takes the source track's language if it knows it.
- It is refused on `yue2` ("vocal_language is an acestep or acemusic param; YuE2 on audio.cpp takes no
  language input") and on an instrumental. Leave it out there.

**Who hears the words.** `[music] lyrics_transcriber` is `whisper` (default), `qwen3_asr` or
`gigaam_asr`; it governs only the player's lyrics (Transcribe, Align, Auto-align and same style's
section words), and it is the person's setting, not yours. With `qwen3_asr` or `gigaam_asr` the
vocals are separated first and a missing server or package is a refusal. With `gigaam_asr`, Align,
Auto-align and same style's section words also hear on GigaAM (Russian and English lyrics only;
another language or a missing package goes to Whisper); `qwen3_asr` never serves them.

---

## Describing a Track

`music_describe_track` asks Music Flamingo 2601 on audio.cpp what a track or take sounds
like: vocals, genre, instruments, mood, BPM, key, style. It describes; it never scores or
ranks. On a cache miss it **borrows the GPU** (about 10.25 GiB) from your turn's local model:
that model stops, Music Flamingo 2601 runs on audio.cpp, and
your next step brings your model back. A cached description returns at once and uses no GPU.
Pass lists (`track_ids`, `take_ids`) for several items so they share one borrow: a turn
borrows at most twice. When the card cannot be borrowed (that limit, the turn's time for the
card, another engine on the card or a request waiting for it) the answer is `card_busy`, and
nothing was described. `refresh: true` re-runs it. It requires Music Flamingo 2601 on audio.cpp
(`[music] describe_alias auto`, the default; `audiocpp` is accepted as an alias for `auto`;
`none` turns it off). The `llama-server` describer path has been retired, so a legacy provider
alias in `config.ini` leaves Describe off with `no_describer` until set to `auto`. When someone
other than the owner asked, the owner is asked first, with the GPU cost on the card.

---

## Rules the Tools Enforce

- **One job at a time.** At most 1 job per turn (`[music] turn_jobs_max`) and at most 2 of
  your jobs queued or running at once (`[music] agent_queue_max`). A second proposal in the
  same turn returns the first job and asks nothing: `This turn already proposed 1 music
  job(s), at most 1 per turn; no new job was made and nothing was asked.`
- **Repeats are safe.** The same request, or the same `idempotency_key`, in this chat returns
  the existing job: `This request repeats a job already made; no new job was made and nothing
  was asked.` Give your own `idempotency_key` when you may retry after an error.
- **Cancel only your own.** `music_cancel_job` works on a job you proposed in this chat;
  another's is refused with `not_your_job`. A running job's engine stays on the card until its
  idle stop. If the person presses Stop on your turn, your queued jobs from it are cancelled.
- **One chat is not another.** A job id from another chat answers `not_your_job` and reveals
  nothing about the job.

---

## Common Errors and What to Do

Failures read `⚠️ <doing> failed: <code>: <message>`.

| What you see | Meaning | Do |
|---|---|---|
| `music_propose_job failed: unsupported: ...` (audio.cpp server or package missing) | That engine is not installed | Tell the owner what is missing; propose with the other engine if `music_capabilities` shows it `available`; missing packages and the audio.cpp server are downloaded from the engine settings |
| `unsupported: needs ACE-Step 1.5 on audio.cpp: ...` | A repaint edit with audio.cpp or ACE-Step missing | The same; `remove_region` needs only ffmpeg |
| `ffmpeg is not on PATH; an edit decodes the track with it (install ffmpeg)` | Edits need ffmpeg | Tell the owner to install it |
| `music_propose_job: type is required ...` / `type is an argument beside params, not inside it` | `type` was left out, or written inside `params` | Call again with `type` and `params` as two arguments; nothing was asked |
| `invalid_params: ...` (names the field) | A param is out of range or wrongly typed | Fix it from the message; nothing was asked |
| `requester_queue_full: ... at most 2 at once` | You already have 2 jobs queued or running | `music_check` them; wait or cancel one |
| `this request cannot be proposed from this chat right now. No job was made.` | A refusal in a turn someone other than the owner asked, or in a multi-node group | Say it cannot be done from here; do not probe |
| `The music job was not proposed: the user declined` / `nobody answered within 60s` | The card was refused or unanswered | Stop; ask the person in chat |
| `job ...: queued` with `waiting for the card: <alias> holds it` | The card is held (a local model, another engine, a lease) | Wait or `check_back`; the person can press "Stop <alias>" in the window; you cannot |
| `job ...: failed` with a `reason:` | The engine failed or the job was interrupted (for example `interrupted by restart`) | Report the reason; propose again only if the person agrees |
| `music_wait refused: this turn has used its wait budget` | 900 s of waiting spent | `music_check` or `check_back` |
| `⚠️ <tool>: the music service did not answer within 20 s.` | The service call timed out | Retry once with `music_check` |
| `describing ... failed: no_describer: ...` | Music Flamingo 2601 on audio.cpp is unavailable, turned off, or `[music] describe_alias` holds a retired provider alias | Tell the owner (install the package under Engines or set Describe source to Auto); skip the description |
| `describing ... failed: card_busy: the card was not borrowed from this turn's model ...` | Your turn could not lend the card to the describer: it has borrowed twice already, its time for the card ran out, or another engine or request stands in the way | Ask the person to describe it from the Music Player (it waits for the card, and the kept description then returns to you at once), or ask again in a later turn; do not retry in this turn |

---

## What Is Not Possible Yet

- **No keeping, discarding, rejecting or exporting by an agent.** The A/B review's Keep and
  Discard, "accept as a new version", and the MP3 / Opus export are the person's actions in
  the window. There is no accept-as-v2.
- **You cannot install an engine.** The person can install model packages and the audio.cpp
  server from the engine settings (with consent).
  DPC starts and stops them. You cannot install any of them. Paths:
  [CONFIGURATION.md `[music]`](../CONFIGURATION.md#music).
- **Several models run on audio.cpp.** Vocal separation, `acemusic`, ACE-Step (songs from text, covers
  and repaints), YuE2 (by backbone, above), the describer (Music Flamingo) and speech to text for the
  lyrics all run there. DPC starts, watches and stops the audio.cpp server (`audiocpp_server`,
  [ADR-058](../decisions/058-dpcs-audio-models-run-on-one-engine-audio-cpp.md)):
  it shows in the engine status as `audiocpp`, holds the card as
  `music:audiocpp`, keeps one model loaded, and unloads it when it lets go of the card. A
  `separate_vocals` job runs on it when the server binary and the Mel-Band RoFormer package are both
  there (on the card when a usable GPU is present, or slowly on the CPU without one); without either, it is unsupported and the capability's reason says why. A `generate_from_text` job on `acemusic` runs on
  it with the ACE Music V1 Flash package, one request per variant; without the server or the package
  `acemusic` is `not_installed` and says which. Each package is loaded at the precision the person chose
  (`audiocpp_mel_band_roformer_precision`: `f16` default or `q8_0`; `audiocpp_ace_music_precision`:
  `q8_0` default, `q4_0` or `f16`; `audiocpp_ace_step_precision`: `bf16` default or `q8_0`;
  `audiocpp_yue2_precision`: `q8_0` default or `bf16`; `audiocpp_qwen3_asr_precision` and
  `audiocpp_gigaam_asr_precision` for the speech models); the person downloads a missing package with its
  Download button in the Music Player's engine settings (or "Install model files" in Create for ACE Music),
  through the consent dialog with its size, expected VRAM and licence. You cannot download a package or change the
  precision: when a reason names a missing package, tell the person where the button is. The server itself is
  downloaded the same way, with "Download audio.cpp server" beside the audio.cpp fields of the engine settings;
  while it is missing the reason reads `audio.cpp is not installed: the person downloads the audio.cpp server (about
  ... GB) with its Download button in the Music Player's engine settings, beside the audio.cpp fields`, or says why
  this machine has no build. Pass that on; do not retry the job until the person has done it. Its other
  keys are `audiocpp_binary`, `audiocpp_port` (9993), `audiocpp_idle_stop_s` and `audiocpp_models_dir`
  ([CONFIGURATION.md `[music]`](../CONFIGURATION.md#music)); it takes WAV only at the model's own
  rate, so DPC converts input with ffmpeg first (44.1 kHz stereo for the separator).
- **Only YuE2 on peer nodes.** A `generate_from_text` job on `yue2` can run on another node's
  engine through `compute` (a `compute_sources` entry of `music_capabilities`,
  [ADR-054](../decisions/054-a-peer-runs-music-jobs-on-another-nodes-engines-through-a-remote-music-provider.md));
  every other job type, ACE-Step and ACE Music run on this node's engines only. A peer can run
  YuE2 on `audio.cpp` (`stock`, `rs-ftw-4.6b-v2`, `rs-ftw-4.6b`; on `stock` with up to
  1 AR + 1 NAR adapter; `rs-tw` is retired for new jobs).
- **No file posting among the thirteen.** `chat_post_file` is a separate tool: it can post a take
  into the chat as an audio attachment, and only when the person asks for it.
- **No scoring.** `music_describe_track`, `music_inspect_track` and QA describe or measure; none of them says which take is best.
- **No spectrogram picture.** `music_inspect_track` gives numbers, not the image the person sees.

---

## Related Documentation

- [DPC Agent Guide](DPC_AGENT_GUIDE.md) — tools, tool access control, the owner card
- [ADR-051](../decisions/051-the-music-player-is-a-dpc-window-over-one-core-music-service.md) — the Music Player and the agent tools (D42-D51)
- [ADR-052](../decisions/052-the-card-lease-lets-every-gpu-client-in-dpc-hold-wait-for-and-yield-the-one-card.md) — the card lease and the self-wait rule
- [ADR-053](../decisions/053-who-asked-decides-what-an-agent-may-do.md) — who asked decides what an agent may do
- [Configuration `[music]`](../CONFIGURATION.md#music) — engine paths, queue limits, describer alias
- [Glossary: `music_*` tools](../GLOSSARY.md#music_-tools), [`check_back`](../GLOSSARY.md#check_back), [self-wait rule](../GLOSSARY.md#self-wait-rule)
