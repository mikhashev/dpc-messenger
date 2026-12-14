"""`vocal_language` on every acestep.cpp request that sings (card NO-PLAYER-OR-AGENT-PATH-TELLS-ACESTEP-THE-LANGUAGE-
OF-THE-LYRICS-...): from-text and song jobs (`/lm`, `/synth`, a cover's `/synth`) and a repaint.

The person's choice wins; left empty, the language is read from the sung text (`music/vocal_language.py`); where
there is no text yet (new lyrics the LM writes), the source track's, from what DPC already records; else none. An
instrumental is `unknown`. yue2.cpp takes no language. A wrong language is worse than none.
"""

import json
import re
import unicodedata
from pathlib import Path

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import region_edit as re_
from dpc_client_core.music import similar
from dpc_client_core.music import vocal_language as vl
from dpc_client_core.music.runner import build_lm_body, build_synth_body
from tests._acestep_helpers import Rig, files_in, free_env, from_text, install_fake_engine
from tests.test_a_region_edit_runs_through_the_runner_into_sibling_takes_with_a_seam_report import (
    EditRig, sidecar_of as edit_sidecar_of)
from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
    LOCAL, TRACK, SongRig, sidecar_of)

DONE = (js.REVIEW, js.FAILED, js.CANCELLED, js.UNSUPPORTED)
RUSSIAN = "[verse]\nМы идём по тихим улицам\nЗдесь горят ночные фонари\n[chorus]\nЭтот город не уснёт"
FRENCH = "[verse]\nJe marche seul dans la nuit\net les lumières sont si loin\ntu ne m'as jamais dit pourquoi"
UNTOLD = "la la la, na na na"


def lm(params):
    return json.loads(build_lm_body(params, 1))


def text_params(**over):
    return js.normalize_params_from_text(from_text(**over))


def song(job_type, **params):
    return js.normalize_params_song(job_type, {"caption": "folk", "engine": "acestep", **params}, track_id=TRACK,
                                    source=LOCAL)


def stored(lines, language=None):
    return {"schema": "mp.lyrics/1", "track_hash": "x", "source": "manual", "language": language,
            "lines": [{"t_start": None, "text": t} for t in lines]}


# -- what the text shows -------------------------------------------------------------------------

TOLD = [
    ("en", "I walk the streets alone tonight\nand all the lights are fading\nbut I am still here waiting"),
    ("de", "Ich gehe durch die Nacht allein\nund alle Lichter sind so weit\nich warte noch auf dich"),
    ("fr", FRENCH),
    ("es", "Camino solo por la noche\ny las luces están tan lejos\npero yo sigo aquí esperando"),
    ("it", "Cammino solo nella notte\ne le luci sono così lontane\nma io sono ancora qui"),
    ("pt", "Eu ando sozinho pela noite\ne as luzes estão tão longe\nmas eu ainda estou aqui"),
    ("pl", "Idę sam przez noc\ni wszystkie światła są tak daleko\nale ja wciąż tu jestem"),
    ("tr", "Gecede yalnız yürüyorum\nve bütün ışıklar çok uzakta\nama ben hâlâ buradayım"),
    ("az", "Gecədə tək gəzirəm və bütün işıqlar uzaqdadır"),
    ("is", "þú sagðir mér aldrei af hverju"),
    ("vi", "Anh đi một mình trong đêm\nnhưng anh vẫn ở đây"),
    ("ru", RUSSIAN),
    ("ru", "я не знаю что мне делать"),                                    # none of ы, э, ё
    ("ru", "я так тебя люблю"),                                            # one word only Russian writes
    ("ru", unicodedata.normalize("NFD", "всё ещё")),
    ("ru", "[verse 2]\n[00:12.30] Мы идём домой"),                         # Latin tags and stamps do not count
    ("uk", "Ми йдемо тихими вулицями, і горять нічні ліхтарі\nя не знаю що мені робити"),
    ("uk", "я не можу без тебе, ти моя доля і я чекаю"),
    ("bg", "Вървим по тихите улици, нощта е дълга\nаз не знам какво да правя без теб"),
    ("sr", "Идемо тихим улицама, ноћ је дуга"),
    ("ko", "나는 밤에 혼자 걷고 있어"),
    ("ja", "夜の街をひとりで歩いている"),
    ("zh", "我一个人走在夜里 灯光那么远"),
    ("yue", "我喺度等緊你 你唔好走咗去"),
    ("el", "Περπατάω μόνος μέσα στη νύχτα"),
    ("he", "אני הולך לבד בלילה"),
    ("ar", "أنا أمشي وحدي في الليلة الطويلة"),
    ("fa", "من تنها در شب قدم می‌زنم و چراغ‌ها دور هستند"),
    ("ur", "میں رات میں اکیلا چلتا ہوں"),
    ("hi", "मैं रात में अकेला चलता हूँ और रोशनी दूर है"),
]

NOT_TOLD = [
    "Ek loop alleen deur die nag\nen al die ligte is so ver\nmaar ek wag nog vir jou",          # Afrikaans
    "Hodim sam skozi noč\nin vse luči so tako daleč\nampak jaz sem še vedno tukaj",             # Slovene
    "Camiño só pola noite\ne as luces están tan lonxe\npero eu sigo aquí",                      # Galician
    "Мы ідзём па ціхіх вуліцах, і гараць ліхтары\nя не ведаю што мне рабіць",                   # Belarusian
    unicodedata.normalize("NFD", "Ты быў тут"),                                                 # its letter decomposed
    "Біз тыныш көшелермен жүреміз",                                                             # Kazakh
    "Одам по тивките улици, ноќта е долга",                                                     # Macedonian
    "म रातमा एक्लै हिँड्छु र उज्यालो टाढा छ",                                                      # Nepali
    "Привет мир",                                                                               # too little
    UNTOLD, "Neon Rain", "amor, amor, amor",
    "kimi no na wa yoru no machi",                                                              # romaji
    "ya idu odin po nochi i vse ogni tak daleko",                                               # transliterated
    "I walk alone tonight and you are gone\nje marche seul et tu es partie\nje vais t'attendre ici",     # a mix
    "Мы идём домой\nwe are going home tonight",                                                 # a mix of scripts
    "", "   \n", "[verse]\n[chorus]", "1 2 3",
]


@pytest.mark.parametrize("code, text", TOLD)
def test_the_language_of_a_text_is_read_where_the_text_shows_it(code, text):
    assert vl.of_text(text) == code and code in js.ACESTEP_VOCAL_LANGUAGES


@pytest.mark.parametrize("text", NOT_TOLD)
def test_a_text_that_cannot_be_told_is_given_no_language(text):
    assert vl.of_text(text) is None


def test_a_stored_records_language_is_read_from_its_text_then_from_its_language_field():
    assert vl.of_record(stored(FRENCH.split("\n"), "eng")) == "fr"          # the text before a tagger's field
    assert vl.of_record(stored([UNTOLD], "eng")) == "en"                    # ID3's three letters
    assert vl.of_record(stored([UNTOLD], "pt-BR")) == "pt"
    assert vl.of_record(stored([], "ja")) == "ja"
    assert vl.of_record(stored([UNTOLD], "ru")) is None                     # the field's script is not the text's
    for field in (None, "unknown", "english", "xx"):
        assert vl.of_record(stored([UNTOLD], field)) is None
    assert vl.of_record(None) is None


# -- from the person's text ----------------------------------------------------------------------


def test_an_explicit_choice_wins_over_what_the_lyrics_show():
    p = text_params(lyrics=RUSSIAN, vocal_language=" EN ")
    assert p["vocal_language"] == "en" and lm(p)["vocal_language"] == "en"
    assert lm(text_params(lyrics=FRENCH, vocal_language="de"))["vocal_language"] == "de"
    assert lm(text_params(lyrics=RUSSIAN, vocal_language="unknown"))["vocal_language"] == "unknown"


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_an_empty_choice_is_not_stored_and_the_lyrics_are_read(empty):
    p = text_params(lyrics=RUSSIAN, vocal_language=empty)
    assert "vocal_language" not in p and lm(p)["vocal_language"] == "ru"
    assert "vocal_language" not in lm(text_params(lyrics=UNTOLD, vocal_language=empty))


def test_an_old_stored_job_without_the_field_still_loads_and_a_hand_set_lyrics_prep_still_counts():
    old = text_params(lyrics=RUSSIAN)
    assert "vocal_language" not in old
    assert js.normalize_params_from_text(old) == old                       # what `validate_job` compares
    assert lm(old)["vocal_language"] == "ru"
    prep = text_params(lyrics=RUSSIAN, lyrics_prep={"vocal_language": "uk"})
    assert lm(prep)["vocal_language"] == "uk"
    assert lm({**prep, "vocal_language": "en"})["vocal_language"] == "en"


@pytest.mark.parametrize("bad", ["russian", "ru-RU", "be", 7, ["ru"]])
def test_a_value_acestep_does_not_list_is_refused(bad):
    with pytest.raises(js.ParamsError) as err:
        text_params(vocal_language=bad)
    assert err.value.field == "vocal_language"


def test_yue2_takes_no_language_and_its_bodies_carry_none():
    with pytest.raises(js.ParamsError, match="yue2.cpp takes no language") as err:
        js.normalize_params_from_text({"lyrics": RUSSIAN, "style": "x", "vocal_language": "ru"})
    assert err.value.field == "vocal_language"
    with pytest.raises(js.ParamsError, match="yue2.cpp takes no language"):
        song("cover", engine="yue2", lyrics=["ты и я"], vocal_language="ru")
    p = song("generate_from_lyrics", engine="yue2", lyrics=RUSSIAN.split("\n"))
    assert "vocal_language" not in json.loads(similar.build_yue2_song_body(p, 1))


def test_an_instrumental_is_unknown_and_takes_no_other_language():
    for lyrics in (None, "[Instrumental]"):
        p = text_params(lyrics=lyrics)
        assert "vocal_language" not in p and lm(p)["vocal_language"] == "unknown"
        assert text_params(lyrics=lyrics, vocal_language="unknown")["vocal_language"] == "unknown"
        with pytest.raises(js.ParamsError, match="instrumental"):
            text_params(lyrics=lyrics, vocal_language="ru")
    with pytest.raises(js.ParamsError, match="instrumental"):
        song("cover", lyrics_mode="none", vocal_language="ru")
    with pytest.raises(js.ParamsError, match="instrumental"):
        song("generate_similar", vocal_language="ru")                      # same style defaults to none
    # the LM writes its own guess over an `unknown`; the /synth body says unknown all the same
    body = json.loads(build_synth_body({"lyrics": "[Instrumental]", "vocal_language": "en"}, seed=1, batch_size=1))
    assert body["vocal_language"] == "unknown"
    sung = json.loads(build_synth_body({"lyrics": RUSSIAN, "vocal_language": "ru"}, seed=1, batch_size=1))
    assert sung["vocal_language"] == "ru"


# -- song jobs -------------------------------------------------------------------------------------


def test_song_bodies_name_the_language_of_what_they_sing():
    lines = RUSSIAN.split("\n")
    cover = lambda **kw: json.loads(similar.build_cover_body(song("cover", **kw), 1))
    assert cover(lyrics=lines)["vocal_language"] == "ru"
    assert cover(lyrics=FRENCH.split("\n"))["vocal_language"] == "fr"
    assert cover(lyrics=lines, vocal_language="uk")["vocal_language"] == "uk"
    assert "vocal_language" not in cover(lyrics=[UNTOLD])
    none = cover(lyrics_mode="none")
    assert none["lyrics"] == "" and none["vocal_language"] == "unknown"

    def similar_lm(source_language=None, **kw):
        return json.loads(similar.build_song_lm_body(song("generate_similar", **kw), 1, source_language))

    assert similar_lm(lyrics_mode="reuse", lyrics=lines)["vocal_language"] == "ru"
    assert similar_lm("fr")["vocal_language"] == "unknown"                 # lyrics_mode none: instrumental
    # new lyrics the LM writes: no text to read, the theme is not lyrics
    new = similar_lm(lyrics_mode="new", lyrics_theme="ночные улицы")
    assert new["lyrics"] == "" and "vocal_language" not in new
    assert similar_lm("fr", lyrics_mode="new")["vocal_language"] == "fr"
    assert similar_lm("fr", lyrics_mode="new", vocal_language="ja")["vocal_language"] == "ja"
    # lines given as new lyrics are text: they are read, not the source
    assert similar_lm("fr", lyrics_mode="new", lyrics=lines)["vocal_language"] == "ru"
    assert "vocal_language" not in similar_lm("fr", lyrics_mode="new", lyrics=[UNTOLD])

    record = song("cover", lyrics=lines)
    assert "vocal_language" not in record and js.check_params_song("cover", record) is None
    chosen = song("generate_from_lyrics", lyrics=lines, vocal_language="Ru")
    assert chosen["vocal_language"] == "ru" and js.check_params_song("generate_from_lyrics", chosen) is None


# -- the runs --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_russian_job_records_ru_as_sent_and_an_instrumental_goes_as_unknown(tmp_path, monkeypatch):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    async with Rig(tmp_path) as rig:
        for lyrics, want in ((RUSSIAN, "ru"), (None, "unknown"), (FRENCH, "fr"), (UNTOLD, None)):
            job = rig.store.create_job("generate_from_text", from_text(lyrics=lyrics, variants=1))
            rig.runner.wake()
            done = await rig.wait_for(job["id"], DONE)
            assert done["state"] == js.REVIEW, done.get("state_reason")
            for name in ("lm.request.json", "synth.request.json"):
                assert json.loads(rig.store.read_payload(job["id"], name)).get("vocal_language") == want, name
            folder = rig.runner.generated_root / job["id"]
            side = json.loads(next(folder / n for n in files_in(folder) if n.endswith(".json"))
                              .read_text(encoding="utf-8"))
            assert side["vocal_language_sent"] == want


@pytest.mark.asyncio
async def test_a_russian_cover_and_same_style_song_run_with_ru(tmp_path, monkeypatch):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    lines = RUSSIAN.split("\n")
    async with SongRig(tmp_path) as rig:
        entry, _ = await rig.source()
        for job_type, extra, names in (
            ("cover", {}, ("synth.request.json",)),
            ("generate_similar", {"lyrics_mode": "reuse"}, ("lm.request.json", "synth.request.json")),
        ):
            job = rig.propose(job_type, entry, {"caption": "folk", "lyrics": lines, "engine": "acestep",
                                                "variants": 1, **extra})
            done = await rig.wait_for(job["id"], DONE)
            assert done["state"] == js.REVIEW, done.get("state_reason")
            for name in names:
                assert json.loads(rig.store.read_payload(job["id"], name))["vocal_language"] == "ru", name
            assert sidecar_of(rig.store.list_takes(job["id"])[0])["vocal_language_sent"] == "ru"


@pytest.mark.asyncio
async def test_new_lyrics_the_lm_writes_take_the_source_tracks_language_when_dpc_has_one(tmp_path, monkeypatch):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    async with SongRig(tmp_path) as rig:
        entry, _ = await rig.source()
        record, asked = {}, []

        async def lyrics_get(track_id):
            asked.append(track_id)
            return record.get("now")

        rig.runner._lyrics_get = lyrics_get

        async def sent(**extra):
            job = rig.propose("generate_similar", entry, {"caption": "folk", "lyrics_mode": "new", "variants": 1,
                                                          "engine": "acestep", **extra})
            done = await rig.wait_for(job["id"], DONE)
            assert done["state"] == js.REVIEW, done.get("state_reason")
            bodies = [json.loads(rig.store.read_payload(job["id"], n)) for n in ("lm.request.json",
                                                                                 "synth.request.json")]
            assert bodies[0].get("vocal_language") == bodies[1].get("vocal_language")
            return bodies[0].get("vocal_language")

        record["now"] = stored(FRENCH.split("\n"))
        assert await sent() == "fr" and asked == [entry["id"]]
        assert await sent(vocal_language="de") == "de" and len(asked) == 1      # chosen: the source is not asked
        record["now"] = stored([UNTOLD], "spa")
        assert await sent() == "es"
        record["now"] = None
        assert await sent() is None


@pytest.mark.asyncio
async def test_a_source_that_is_a_dpc_take_gives_the_language_its_own_record_says_was_sent(tmp_path, monkeypatch):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    async with SongRig(tmp_path) as rig:                      # no lyrics hook: only the take's record is left
        first = rig.store.create_job("generate_from_text", from_text(lyrics=UNTOLD, vocal_language="it", variants=1))
        rig.runner.wake()
        done = await rig.wait_for(first["id"], DONE)
        assert done["state"] == js.REVIEW, done.get("state_reason")
        entry = rig.library.get_entry(rig.store.list_takes(first["id"])[0]["library_track_id"])
        job = rig.propose("generate_similar", entry, {"caption": "folk", "lyrics_mode": "new", "variants": 1,
                                                      "engine": "acestep"})
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert json.loads(rig.store.read_payload(job["id"], "lm.request.json"))["vocal_language"] == "it"


# -- repaint ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, base_lyrics, want", [
    ({"lyrics": FRENCH}, None, "fr"),
    ({"lyrics": FRENCH, "vocal_language": "de"}, None, "de"),
    ({"lyrics": "[Instrumental]"}, None, "unknown"),
    ({"lyrics": UNTOLD}, None, None),
    ({}, stored(RUSSIAN.split("\n")), "ru"),                    # the track's stored lyrics are what it sings
    ({}, None, None),                                           # nothing known
])
async def test_a_repaint_names_the_language_of_the_lyrics_it_sends(tmp_path, monkeypatch, extra, base_lyrics, want):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    async with EditRig(tmp_path, base_lyrics=base_lyrics) as rig:
        entry, _ = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "folk", **extra})
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert json.loads(rig.store.read_payload(job["id"], "synth.request.json")).get("vocal_language") == want
        assert edit_sidecar_of(rig.store.list_takes(job["id"])[0])["vocal_language_sent"] == want


@pytest.mark.asyncio
@pytest.mark.parametrize("extra, want", [
    ({}, "it"),                                      # the same words: the language chosen for them stays
    ({"vocal_language": "es"}, "es"),                # a new choice wins
    ({"lyrics": FRENCH}, "fr"),                      # other words are read
])
async def test_a_repaint_keeps_the_language_the_base_sang_the_same_words_in(tmp_path, monkeypatch, extra, want):
    free_env(monkeypatch)
    install_fake_engine(tmp_path)
    # The base's record says Italian for French words: only the record can give "it".
    monkeypatch.setattr("dpc_client_core.music.runner._base_record",
                        lambda path: {"lyrics": FRENCH.replace("Je", "Moi"), "vocal_language_sent": "it"})
    async with EditRig(tmp_path) as rig:
        entry, _ = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "folk", **extra})
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert json.loads(rig.store.read_payload(job["id"], "synth.request.json")).get("vocal_language") == want


@pytest.mark.parametrize("text", ["Она зна све о нама", "Она не знае дека сум тука"])
def test_a_word_serbian_and_macedonian_also_write_does_not_make_a_text_russian(text):
    assert vl.of_text(text) is None


def test_the_edit_door_takes_a_repaints_language_and_refuses_it_where_it_means_nothing():
    def norm(action="regenerate_region", **params):
        return re_.normalize_params_edit(action, params, {"t_start": 1.0, "t_end": 2.0}, duration_s=6.0)

    assert "vocal_language" not in norm() and "vocal_language" not in norm(vocal_language="")
    assert norm(vocal_language=" FR ")["vocal_language"] == "fr"
    for action, params in (("remove_region", {"vocal_language": "fr"}),
                           ("fix_seam", {"vocal_language": "french"}),
                           ("regenerate_region", {"lyrics": "[Instrumental]", "vocal_language": "fr"})):
        with pytest.raises(re_.EditError) as err:
            norm(action, **params)
        assert err.value.field == "vocal_language", (action, params)


# -- the doors -------------------------------------------------------------------------------------


def test_the_agent_tool_names_the_param_and_says_to_ask_when_there_is_no_text():
    from dpc_client_core.dpc_agent.tools import music as tool
    entry = next(t for t in tool.get_tools() if t.name == "music_propose_job")
    said = entry.schema["parameters"]["properties"]["params"]["description"]
    assert "vocal_language" in said and "ask them which one before proposing" in said


def test_the_players_list_is_the_cores_without_unknown():
    ts = (Path(__file__).resolve().parents[2] / "ui" / "src" / "lib" / "utils" / "musicCreate.ts").read_text(
        encoding="utf-8")
    block = re.search(r"export const VOCAL_LANGUAGES[^=]*=\s*\[(.*?)\];", ts, re.S)
    assert block, "VOCAL_LANGUAGES is not in musicCreate.ts"
    assert re.findall(r"'([a-z]+)'", block.group(1)) == [c for c in js.ACESTEP_VOCAL_LANGUAGES if c != "unknown"]
