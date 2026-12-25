"""A per-call effort word the model's template lacks falls to the alias's own word.

Mike's call, DPC Project team chat 308, 2026-12-16 (card AN-EFFORT-WORD-THE-TEMPLATE-
LACKS-IS-SENT-AS-XHIGH-THE-MOST-EXPENSIVE-RUNG): no rounding up or down — what is set
for the model in AI Providers is what goes out. The alias's `reasoning_effort` when it
has one the template accepts, else the template's own default (Strata sends it; a
llama.cpp alias sends nothing, which the template answers with that default).
"""

import logging

import pytest

from dpc_client_core.providers.llamacpp_server_provider import LlamaServerProvider

from tests.test_an_effort_nobody_chose_is_never_sent_and_a_peers_cap_ranks_by_depth import (
    QWEN4, _clean_registry, _strata,  # noqa: F401 - the fixture is autouse
)


class _Llama:
    """The two real methods over a llama.cpp alias's effort state."""

    _template_effort = LlamaServerProvider._template_effort
    _accepted_effort = LlamaServerProvider._accepted_effort

    def __init__(self, efforts, alias_word=None):
        self.alias = "q"
        self._template_efforts = efforts
        self._reasoning_effort_raw = alias_word
        self._effort_translation_logged = False
        self._unaccepted_effort_warned = set()


# --- Strata ------------------------------------------------------------------------------


def test_strata_sends_the_aliass_word_for_a_word_the_model_lacks(tmp_path):
    p, _ = _strata(tmp_path, QWEN4, reasoning_effort="low")
    assert p._build_extra_body("medium")["chat_template_kwargs"] == {"reasoning_effort": "low"}


def test_strata_with_no_alias_word_sends_the_templates_default(tmp_path):
    p, _ = _strata(tmp_path, QWEN4)
    assert p._build_extra_body("medium")["chat_template_kwargs"] == {"reasoning_effort": "high"}


def test_strata_passes_an_accepted_per_call_word_over_the_aliass(tmp_path):
    p, _ = _strata(tmp_path, QWEN4, reasoning_effort="low")
    assert p._build_extra_body("xhigh")["chat_template_kwargs"] == {"reasoning_effort": "xhigh"}


def test_strata_off_from_the_alias_turns_thinking_off_for_a_word_the_model_lacks(tmp_path):
    p, _ = _strata(tmp_path, QWEN4, reasoning_effort="off")
    assert p._build_extra_body("medium")["chat_template_kwargs"] == {"enable_thinking": False}


# --- llama.cpp ---------------------------------------------------------------------------


@pytest.mark.parametrize("requested, alias_word, expected", [
    ("medium", "low", "low"),        # the case of the card
    ("Medium ", "low", "low"),       # case and whitespace
    ("medium", None, None),          # nothing set: the template's default
    ("medium", "medium", None),      # the alias's word is not accepted either
    ("medium", "off", "off"),
    ("max", "low", "xhigh"),         # a fleet word still folds onto a rung the model has
    ("xhigh", "low", "xhigh"),       # an accepted per-call word wins
    (None, "low", "low"),            # no per-call word: the alias's
    ("", "low", None),               # an empty word keeps its old path: nothing sent
])
def test_llama_resolves_a_word_the_model_lacks_to_the_aliass(requested, alias_word, expected):
    p = _Llama(("xhigh", "low"), alias_word)
    assert p._template_effort(requested) == expected


def test_a_fold_onto_a_rung_the_model_lacks_falls_to_the_aliass_word_too():
    assert _Llama(("medium", "low"), "low")._template_effort("max") == "low"


def test_the_substitution_is_reported_once_per_word(caplog):
    p = _Llama(("xhigh", "low"), "low")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            p._template_effort("medium")
        p._template_effort("minimal")
    lines = [r.getMessage() for r in caplog.records if "not a word this model's template" in r.getMessage()]
    assert len(lines) == 2
    assert "'medium'" in lines[0] and "sending low" in lines[0]
