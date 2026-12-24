"""The language Whisper heard reaches the lyrics record as a code, and names a text that says nothing of its own; a text
that does, or a script that rules the heard language out, wins (`lyrics.transcript_lyrics`, `vocal_language`)."""

from dpc_client_core.music import lyrics, vocal_language


def _record(text, language):
    result = {"text": text, "language": language, "provider": "local_whisper",
              "segments": [{"start": 0.0, "end": 2.0, "text": text}]}
    record, info = lyrics.transcript_lyrics("h" * 64, result)
    assert record["language"] == info["language"] == vocal_language.code_of(language)
    return record


def test_a_russian_hearing_reaches_the_record_and_names_a_short_text_with_no_language_clue():
    record = _record("ла ла ла", "ru")
    assert vocal_language.of_text("ла ла ла") is None          # the text alone says nothing
    assert vocal_language.of_record(record) == "ru"            # the heard language does


def test_a_text_that_names_a_language_keeps_its_own_and_a_foreign_script_drops_the_heard_one():
    assert vocal_language.of_record(_record("Я не знаю, что ты хочешь, когда говоришь мне это", "ru")) == "ru"
    assert vocal_language.of_text("Я не знаю, что ты хочешь, когда говоришь мне это") == "ru"
    # Whisper heard Russian but the line is Latin letters: the script rules the language out.
    assert vocal_language.of_record(_record("la la la", "ru")) is None


def test_an_unknown_hearing_stores_no_language():
    result = {"text": "ла ла ла", "language": "unknown", "provider": "local_whisper",
              "segments": [{"start": 0.0, "end": 2.0, "text": "ла ла ла"}]}
    record, info = lyrics.transcript_lyrics("h" * 64, result)
    assert record["language"] is None and info["language"] is None
