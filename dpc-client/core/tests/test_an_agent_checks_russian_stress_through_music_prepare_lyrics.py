"""`music_prepare_lyrics`: an agent checks a lyrics text against the Russian stress dictionary before it
proposes a song with it. An agent once imported `lyrics_prep` by itself, passed no dictionary, was told
`missing` and reported an installed dictionary as absent; it then marked the lyrics by hand, with wrong
stresses. The command is the real one over a small dictionary; no engine and no GPU."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, Asker
from dpc_client_core.dpc_agent.owner_approval import Ask, Refuse
from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext, ToolRegistry
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import lyrics_prep as lp
from dpc_client_core.music.commands import MusicCommandsMixin
from tests.test_lyrics_prep_counts_syllables_flags_meter_audits_marks_and_resolves_stress_from_a_dictionary import (
    A, build_dictionary)

FRIEND = Asker(ASKER_HUMAN, "Miron", "dpc-node-friend", is_owner=False, verified=True)


class Service(MusicCommandsMixin):
    def __init__(self, home):
        self.settings = SimpleNamespace(dpc_home_dir=home, get_model_files_dir=lambda: home / "models")


@pytest.fixture
def home(tmp_path):
    yield tmp_path
    lp.close_dictionaries()


@pytest.fixture
def installed(home):
    target = lp.default_dictionary_path(home / "models")
    target.parent.mkdir(parents=True)
    build_dictionary(target)
    return home


def context(home, asker=None):
    if asker is None:
        return ToolContext(agent_root=home / "agent-a", turn_class="owner", message_source="ui",
                           conversation_id="chat-1", dpc_service=Service(home))
    return ToolContext(agent_root=home / "agent-a", turn_class="other_node", message_source="group", asker=asker,
                       open_layers=frozenset(), conversation_id="group-1", dpc_service=Service(home))


def check(home, lyrics, **kw):
    """The tool's answer as the agent gets it: the tool in a thread, the command on the service loop."""
    async def go():
        ctx = context(home)
        ctx.agent_event_loop = asyncio.get_running_loop()
        return await asyncio.to_thread(music_tools.music_prepare_lyrics, ctx, lyrics, **kw)
    return asyncio.run(go())


def test_a_wrong_mark_is_named_with_the_dictionarys_stress_and_a_right_one_is_not(installed):
    out = json.loads(check(installed, f"[verse]\nлю{A}бовь\nладо{A}нь\nЛю{A}бовь"))
    assert out["marks_against_the_dictionary"] == {
        "words": [{"word": f"лю{A}бовь", "dictionary_has": [f"любо{A}вь"], "lines": [2, 4]}]}
    assert out["marks_added"] == 0 and "marked_lyrics" not in out   # the author's marks are kept, none is added
    assert out["dictionary"] == {"state": "ok"}


def test_a_homograph_comes_with_its_readings_and_gets_no_mark_while_a_sure_word_does(installed):
    out = json.loads(check(installed, "[verse]\nдома огонь\nелка"))
    assert out["ambiguous"]["words"] == [{"word": "дома", "readings": [f"до{A}ма", f"дома{A}"], "lines": [2]}]
    assert out["marked_lyrics"] == f"[verse]\nдома ого{A}нь\nёлка"
    assert out["marks_added"] == 2


def test_the_marked_text_goes_into_a_same_style_song_with_its_marks(installed):
    """The same-style form and the agent send the marked text as `lyrics` under `lyrics_mode` new."""
    marked = json.loads(check(installed, "[verse]\nогонь\n\nелка\n"))["marked_lyrics"]
    params = js.normalize_params_song(
        "generate_similar", {"caption": "x", "lyrics_mode": "new", "lyrics": marked, "duration_s": 60},
        track_id="trk_0123456789abcdef", source={"kind": "local", "content_hash": "md5:" + "a" * 32, "duration_s": 200.0})
    assert params["lyrics"] == ["[verse]", f"ого{A}нь", "", "ёлка"]


def test_a_word_the_dictionary_lacks_is_named(installed):
    out = json.loads(check(installed, "бармаглот огонь"))
    assert out["not_in_dictionary"]["words"] == [{"word": "бармаглот", "lines": [1]}]


def test_a_mark_on_a_consonant_is_unusable_not_a_contradiction(installed):
    out = json.loads(check(installed, f"лад{A}онь"))
    assert [w["word"] for w in out["unusable_marks"]["words"]] == [f"лад{A}онь"]
    assert "marks_against_the_dictionary" not in out


def test_without_the_file_it_says_missing_once_and_lists_no_word_as_unknown(home):
    out = json.loads(check(home, "огонь ладонь"))
    assert out["dictionary"]["state"] == "missing" and "not installed" in out["dictionary"]["message"]
    assert "not_in_dictionary" not in out and out["counts"]["unknown"] == 2


def test_an_engine_that_reads_no_marks_is_given_no_marked_text(installed):
    out = json.loads(check(installed, "огонь", engine="acestep"))
    assert out["engine"] == {"key": "acestep", "reads_stress_marks": False}
    assert out["marks_added"] == 0 and "marked_lyrics" not in out


def test_english_lyrics_have_nothing_to_name(installed):
    out = json.loads(check(installed, "[verse]\nHello world"))
    assert set(out) == {"dictionary", "engine", "counts", "marks_added"}


def test_a_long_list_is_cut_and_says_how_many_are_left(installed, monkeypatch):
    monkeypatch.setattr(music_tools, "PREPARED_WORDS_MAX", 2)
    three = json.loads(check(installed, "бабаба вававава гагагага"))["not_in_dictionary"]
    assert len(three["words"]) == 2 and three["not_shown"] == 1
    assert "not_shown" not in json.loads(check(installed, "бабаба вававава"))["not_in_dictionary"]


@pytest.mark.parametrize("lyrics,engine,says", [
    ("", "yue2", "lyrics is required"), ("  \n", "yue2", "lyrics is required"), (None, "yue2", "lyrics is required"),
    ("огонь", "suno", "engine must be one of"),
])
def test_a_bad_argument_is_refused_in_words_and_before_any_card(home, lyrics, engine, says):
    assert says in check(home, lyrics, engine=engine)
    answer = music_tools._prepare_lyrics_approval(context(home, FRIEND), {"lyrics": lyrics, "engine": engine})
    assert isinstance(answer, Refuse)


def test_too_long_a_text_is_the_commands_refusal(home):
    assert "text_too_long" in check(home, "о" * 50001)


def test_it_is_off_by_default_and_a_friends_request_asks_the_owner_on_a_card_without_the_text(home):
    entry = {e.name: e for e in music_tools.get_tools()}["music_prepare_lyrics"]
    assert entry.default_enabled is False and entry.owner_approval_for_others is True
    answer = entry.approval_check(context(home, FRIEND), {"lyrics": "огонь"})
    assert isinstance(answer, Ask) and "5 characters" in answer.details and "огонь" not in answer.details
    assert "Nothing was run" in music_tools.music_prepare_lyrics(context(home, FRIEND), "огонь")


def test_the_propose_tool_sends_the_agent_to_the_check(home):
    tools = {e.name: e for e in music_tools.get_tools()}
    said = tools["music_propose_job"].schema["parameters"]["properties"]["params"]["description"]
    assert "music_prepare_lyrics" in said
    assert ToolRegistry(agent_root=home).get_timeout("music_prepare_lyrics") == 30
