"""The describer asks twice (card DESCRIBE-SOURCE-ANSWERS-VOCALS-NONE-FOR-A-SUNG-TRACK-SO-A-SAME-STYLE-SONG-IS-
ASKED-FOR-AS-INSTRUMENTAL): asked for the JSON alone, Music Flamingo answered vocals none for a sung Russian track,
so a same-style song was asked for as instrumental; asked first for its own free description and then with that
answer as the conversation's earlier turn, it was right 9 of 9 in CC's probes (2026-11-29).

So each window is heard in two calls: the free description (the model card's prompt, no `response_format`), then
the fixed JSON prompt with `earlier_turn` carrying the first answer. The first answer is the model's text about a
recording (it may quote lyrics), so it reaches the second call and nothing else — not the record, not the stored
document, no log — and it may end at its ceiling, passed on as it came. An empty first answer loses the earlier
turn rather than sending a blank one. The free answer's ceiling sits in the second turn's context, so a source is
whole only to about 554 s on a 16384-token context.
"""

import json
import logging
from pathlib import Path

import pytest

from dpc_client_core.music import describe

ANSWER = {"genre": "kazakh folk", "tags": ["dombra", "ballad"], "instruments": ["dombra", "voice"], "vocals": "male",
          "bpm": 96, "key": "D minor", "time_signature": "3/4", "mood": "wistful",
          "style": "kazakh folk ballad, dombra, male vocals, wistful"}
JSON = json.dumps(ANSWER)


class _Scripted:
    """The describer's engine as a fake: it answers from a list (an entry may be an exception to raise) and
    records every call's prompt, audio name and kwargs; `get_last_usage` answers for the last call made."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.config = {"type": "llamacpp_server", "gguf_path": "D:/m/music-flamingo-hf.Q8_0.gguf"}
        self.model = None
        self._usage = {}

    def supports_audio(self):
        return True

    def server_window(self):
        return 16384

    def get_last_usage(self):
        return self._usage

    async def generate_with_audio(self, prompt, audio, **kwargs):
        self.calls.append((prompt, Path(audio).name, kwargs))
        step = self.script[len(self.calls) - 1]
        if isinstance(step, BaseException):
            raise step
        answer, self._usage = step
        return answer


def _usage_of(tokens, finish="stop"):
    return {"prompt_tokens": tokens, "completion_tokens": 90, "finish_reason": finish}


def _copy_decoder(seen):
    def decode(src, dest, start, length):
        seen.append((start, length))
        Path(dest).write_bytes(Path(src).read_bytes())
    return decode


@pytest.mark.asyncio
async def test_a_whole_source_is_asked_first_freely_then_under_the_schema_with_the_first_answer_as_earlier_turn(
        tmp_path, caplog):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    free = "A Kazakh folk ballad: a male voice sings in D minor over a circling dombra, about 96 bpm."
    model = _Scripted([(free, _usage_of(4800)), (JSON, _usage_of(5300))])
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.music.describe"):
        doc = await describe.describe_audio(model, "music_flamingo", src, source_s=237.4,
                                            content_hash="md5:" + "b" * 32, work_dir=tmp_path / "w",
                                            decode=_copy_decoder([]))
    assert len(model.calls) == 2
    (p1, w1, k1), (p2, w2, k2) = model.calls
    assert p1 == describe.describe_free_prompt() and w1 == w2 == "describe.w0.wav.part"
    assert "response_format" not in k1 and "earlier_turn" not in k1
    assert k1["max_tokens"] == describe.DESCRIBE_FREE_MAX_TOKENS and k1["temperature"] == 0.0
    assert p2 == describe.describe_prompt(None)                              # the whole song, no excerpt words
    assert k2["response_format"]["json_schema"]["name"] == describe.DESCRIBE_SCHEMA_NAME
    assert k2["max_tokens"] == describe.DESCRIBE_MAX_TOKENS and k2["temperature"] == 0.0
    assert k2["earlier_turn"] == {"prompt": describe.describe_free_prompt(), "answer": free}
    assert doc["schema"] == describe.DESCRIBE_SCHEMA == "dpc.music-describe/2"
    assert doc["status"] == "done" and doc["whole"] is True and doc["answer"] == ANSWER
    assert "free_answer_blank" not in doc                                          # both turns ran: an ordinary record
    assert doc["usage"] == [{"free": _usage_of(4800), "json": _usage_of(5300)}]   # one entry, both calls
    assert not [r for r in caplog.records if r.name == "dpc_client_core.music.describe"
                and r.levelno == logging.WARNING]                           # nothing to warn about
    assert not list((tmp_path / "w").iterdir())                               # the decoded window is removed


@pytest.mark.asyncio
async def test_a_windowed_long_source_takes_the_two_turns_in_every_window_with_its_own_first_answer(tmp_path):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    frees = ["The opening: a dombra alone, then the voice enters.",
             "The middle: the chorus, two voices in thirds over the strum.",
             "The end: the last verse, quiet, a hum behind the dombra."]
    script = []
    for i, text in enumerate(frees):
        script += [(text, _usage_of(3000 + i)), (JSON, _usage_of(3500 + i))]
    model, seen = _Scripted(script), []
    doc = await describe.describe_audio(model, "music_flamingo", src, source_s=900.0,
                                        content_hash="md5:" + "b" * 32, work_dir=tmp_path / "w",
                                        decode=_copy_decoder(seen))
    assert len(model.calls) == 6                                              # free/json, three times over
    windows = [(0.0, 120.0), (390.0, 510.0), (780.0, 900.0)]
    for i, window in enumerate(windows):
        p1, w1, k1 = model.calls[2 * i]
        p2, w2, k2 = model.calls[2 * i + 1]
        assert p1 == describe.describe_free_prompt() and w1 == w2 == f"describe.w{i}.wav.part"
        assert "response_format" not in k1
        assert p2 == describe.describe_prompt(window)                         # each window its own excerpt words
        assert k2["earlier_turn"] == {"prompt": describe.describe_free_prompt(), "answer": frees[i]}
    assert seen == [(0.0, 120.0), (390.0, 120.0), (780.0, 120.0)]            # decoded at the windows' offsets
    assert doc["whole"] is False and len(doc["usage"]) == 3
    assert doc["usage"][1] == {"free": _usage_of(3001), "json": _usage_of(3501)}


@pytest.mark.asyncio
async def test_a_first_answer_cut_at_its_ceiling_is_passed_on_as_it_came(tmp_path):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    cut = "A slow ballad in D minor that a male voice sings, the dombra answering each line, and the room re"
    model = _Scripted([(cut, _usage_of(4800, finish="length")), (JSON, _usage_of(5300))])
    doc = await describe.describe_audio(model, "music_flamingo", src, source_s=237.4, content_hash=None,
                                        work_dir=tmp_path / "w", decode=_copy_decoder([]))
    assert model.calls[1][2]["earlier_turn"] == {"prompt": describe.describe_free_prompt(), "answer": cut}
    assert doc["status"] == "done" and doc["answer"]["vocals"] == "male"     # the second turn was still right


@pytest.mark.asyncio
async def test_a_blank_first_answer_asks_the_json_alone_warns_and_is_never_kept(tmp_path, caplog):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    h = "md5:" + "e" * 32
    model = _Scripted([("  ", _usage_of(4800)), (JSON, _usage_of(5300))])
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.music.describe"):
        doc = await describe.describe_audio(model, "music_flamingo", src, source_s=237.4, content_hash=h,
                                            work_dir=tmp_path / "w", decode=_copy_decoder([]))
        describe.write_cached(tmp_path, doc)
    assert len(model.calls) == 2 and "earlier_turn" not in model.calls[1][2]
    assert model.calls[1][0] == describe.describe_prompt(None)
    assert doc["status"] == "done" and doc["answer"]["bpm"] == 96
    assert doc["free_answer_blank"] is True
    warned = [r for r in caplog.records
              if r.name == "dpc_client_core.music.describe" and r.levelno == logging.WARNING]
    assert len(warned) == 1 and h in warned[0].getMessage()
    assert "asked for alone" in warned[0].getMessage() and "not kept" in warned[0].getMessage()
    assert not list((tmp_path / "music" / "describe").glob("*.json"))          # nothing was kept for this hash
    hand = {"schema": describe.DESCRIBE_SCHEMA, "status": "done", "source_content_hash": h, "answer": ANSWER,
            "free_answer_blank": True}                                              # a stored one is not read either
    path = describe.cache_path(tmp_path, h)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(hand), encoding="utf-8")
    assert describe.read_cached(tmp_path, h) is None


@pytest.mark.asyncio
async def test_a_blank_first_answer_in_one_window_of_many_names_that_window_and_the_rest_keep_both_turns(
        tmp_path, caplog):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    frees = ["The opening: a dombra alone, then the voice enters.", "   ",
             "The end: the last verse, quiet, a hum behind the dombra."]
    script = []
    for i, text in enumerate(frees):
        script += [(text, _usage_of(3000 + i)), (JSON, _usage_of(3500 + i))]
    model = _Scripted(script)
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.music.describe"):
        doc = await describe.describe_audio(model, "music_flamingo", src, source_s=900.0,
                                            content_hash="md5:" + "b" * 32, work_dir=tmp_path / "w",
                                            decode=_copy_decoder([]))
        describe.write_cached(tmp_path, doc)
    assert doc["free_answer_blank"] is True
    warned = [r for r in caplog.records
              if r.name == "dpc_client_core.music.describe" and r.levelno == logging.WARNING]
    assert len(warned) == 1 and "[390.0, 510.0)" in warned[0].getMessage()    # the middle window alone
    assert model.calls[1][2]["earlier_turn"]["answer"] == frees[0]            # the others keep both turns
    assert "earlier_turn" not in model.calls[3][2]                            # the blank window's JSON call
    assert model.calls[5][2]["earlier_turn"]["answer"] == frees[2]
    assert not list((tmp_path / "music" / "describe").glob("*.json"))         # and nothing of it is kept


@pytest.mark.asyncio
async def test_a_first_call_that_raises_fails_the_description_and_the_second_is_never_made(tmp_path):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    model = _Scripted([RuntimeError("the child died mid-call"), (JSON, _usage_of(5300))])
    with pytest.raises(describe.DescribeError) as err:
        await describe.describe_audio(model, "music_flamingo", src, source_s=237.4, content_hash=None,
                                      work_dir=tmp_path / "w", decode=_copy_decoder([]))
    assert err.value.code == "failed" and "RuntimeError: the child died mid-call" in err.value.message
    assert len(model.calls) == 1
    assert not list((tmp_path / "w").iterdir())                               # the decoded window is removed


@pytest.mark.asyncio
async def test_the_first_answer_is_kept_nowhere_but_the_conversation(tmp_path, caplog):
    src = tmp_path / "song.wav"
    src.write_bytes(b"RIFF")
    sentinel = "and the night road hums dpc-sentinel-8127 while the dombra answers"
    model = _Scripted([(sentinel, _usage_of(4800)), (JSON, _usage_of(5300))])
    # the describer's logger only: this provider is a fake that never logs; the provider's own logging is pinned
    # in test_an_audio_model_is_a_llama_server_engine.py
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.music.describe"):
        doc = await describe.describe_audio(model, "music_flamingo", src, source_s=237.4,
                                            content_hash="md5:" + "e" * 32, work_dir=tmp_path / "w",
                                            decode=_copy_decoder([]))
        describe.write_cached(tmp_path, doc)
    assert doc["status"] == "done" and sentinel not in json.dumps(doc)
    kept = list((tmp_path / "music" / "describe").glob("*.json"))
    assert len(kept) == 1 and sentinel not in kept[0].read_text(encoding="utf-8")
    assert not any(sentinel in r.getMessage() for r in caplog.records)


def test_the_free_answers_ceiling_is_reserved_so_a_source_is_whole_only_to_554_s():
    assert describe.plan_windows(554.0, 16384) == [(0.0, 554.0)]
    assert describe.plan_windows(555.0, 16384) == [(0.0, 120.0), (217.5, 337.5), (435.0, 555.0)]
    assert describe.plan_windows(554.0, None) == [(0.0, 554.0)]              # no context: the same default
    assert describe.plan_windows(555.0, None) == [(0.0, 120.0), (217.5, 337.5), (435.0, 555.0)]


def test_descriptions_stored_under_the_single_ask_schema_are_not_read_again(tmp_path):
    h = "md5:" + "f" * 32
    old = {"schema": "dpc.music-describe/1", "status": "done", "source_content_hash": h, "answer": ANSWER}
    path = describe.cache_path(tmp_path, h)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(old), encoding="utf-8")
    assert describe.read_cached(tmp_path, h) is None                         # the single ask made it: asked again
    path.write_text(json.dumps(dict(old, schema=describe.DESCRIBE_SCHEMA)), encoding="utf-8")
    assert describe.read_cached(tmp_path, h)["answer"]["bpm"] == 96
    fresh = {"schema": describe.DESCRIBE_SCHEMA, "status": "done", "source_content_hash": h, "answer": ANSWER}
    describe.write_cached(tmp_path, fresh)
    assert '"dpc.music-describe/2"' in describe.cache_path(tmp_path, h).read_text(encoding="utf-8")
