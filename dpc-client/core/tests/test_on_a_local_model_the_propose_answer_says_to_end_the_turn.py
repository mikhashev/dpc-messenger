"""On a local model the propose answer says to end the turn.

The tool description already says the job starts only after the turn ends; the answer itself, when
this turn holds the card on a local model, says it too, and that a check_back is how the job is seen.
"""

from __future__ import annotations

from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.music import job_schemas as js


def _lines(n: int) -> str:
    return "[verse]\n" + "\n".join(f"line number {i}" for i in range(n)) + "\n"


def _yue2(lyrics, **over):
    return {"style": "warm piano, slow", "lyrics": lyrics, "variants": 1, "duration_s": 60, "seed": 7,
            "engine": "yue2", **over}


def test_on_a_local_model_the_answer_says_to_end_the_turn(monkeypatch):
    job = {"id": "job_x", "state": js.QUEUED, "type": js.GENERATE_FROM_TEXT, "params": _yue2(_lines(3))}
    monkeypatch.setattr(music_tools, "_local_alias_held", lambda: "strata-27b")
    local = music_tools._after_propose_hint(job)
    assert "End this turn now" in local and "starts after this turn ends" in local, local
    assert "A check_back is how you see the job" in local and "job_x" in local, local
    monkeypatch.setattr(music_tools, "_local_alias_held", lambda: None)
    hosted = music_tools._after_propose_hint(job)
    assert "End this turn now" not in hosted and "music_wait" in hosted, hosted
