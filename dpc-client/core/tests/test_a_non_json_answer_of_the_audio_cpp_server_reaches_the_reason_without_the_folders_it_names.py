"""A 200 answer that is not JSON goes into the job's reason as the server said it, cut to 200 characters
(`AudioCppServer._post_json`). The reason reaches a peer and the log, so the folders the text names are cut first,
as `_error_of` cuts them in an error answer, and the cut comes after (a path never survives as a half)."""

import asyncio

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import MusicEngineError



class _Answer:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def json(self):
        raise ValueError("not JSON")


class _Client:
    def __init__(self, answer):
        self._answer = answer

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        return self._answer


class _Server(ac.AudioCppServer):
    base_url = "http://127.0.0.1:1"       # the property reads a port the start decided; this call never connects


def _engine(text):
    engine = object.__new__(_Server)
    engine._last_used = 0.0
    engine._client = lambda timeout: _Client(_Answer(text))
    return engine


def _reason_of(text):
    with pytest.raises(MusicEngineError) as err:
        asyncio.run(_engine(text)._post_json("/v1/tasks/run", {"a": 1}, 5.0))
    assert err.value.code == "engine_refused"
    return err.value.message


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_a_non_json_answer_names_no_folder(tmp_path, sep):
    path = str(tmp_path / "someowner" / "models" / "x.gguf").replace("\\", sep).replace("/", sep)
    message = _reason_of(f"Bad gateway: cannot open {path} for reading")
    assert message.startswith("POST /v1/tasks/run answered no JSON: ")
    assert "x.gguf" in message
    assert "someowner" not in message and str(tmp_path) not in message


def test_a_non_json_answer_without_a_path_is_kept_as_it_is():
    assert _reason_of("Bad gateway") == "POST /v1/tasks/run answered no JSON: Bad gateway"


def test_a_long_non_json_answer_is_cut_after_the_cleaning_and_a_path_across_the_cut_is_gone_too(tmp_path):
    # A path that begins before the 200th character and runs past it: cleaned whole, then cut, so no half of it is left.
    folder = (tmp_path / "someowner" / "models").as_posix()
    text = "x" * 150 + f" {folder}/a-very-long-name.gguf " + "y" * 400
    message = _reason_of(text)
    tail = message.split("answered no JSON: ", 1)[1]
    assert len(tail) <= 200
    assert "someowner" not in message and str(tmp_path) not in message and tmp_path.parent.name not in tail
    # the same text with the path far beyond the cut leaves the head of the text, cut at 200
    plain = _reason_of("z" * 500).split("answered no JSON: ", 1)[1]
    assert plain == "z" * 200
