"""The effort word on the wire is the model's own, and a peer's cap ranks words by depth.

Two defects found in the audit of hardcoded per-model constants (Mike, DPC Project
team chat 289-292, 2026-12-16; cards A-TEMPLATE-DEFAULT-WRITTEN-AS-AN-IF-IS-NOT-READ-
SO-STRATA-SENDS-AN-INVENTED-XHIGH and A-PEERS-EFFORT-CAP-RANKS-THE-TEMPLATES-WORDS-IN-
THE-ORDER-THEY-ARE-LISTED-SO-THE-CAP-IS-INVERTED):

- the default a chat template applies was read only when spelled
  `reasoning_effort | default('word')`; qwen4-35b spells it `... else 'high'`, so
  DPC found none and sent `xhigh`, a rung above the model's own;
- the cap on a peer's effort ranked words by the order the template lists them,
  and both live templates list them deepest first.
"""

import pytest

from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import effort_dictionary_of
from dpc_client_core.managers.strata_supervisor import reasoning_effort_error
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.providers import StrataProvider
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS

from tests.test_strata_supervisor import _install

# The guard and default as the two live templates write them.
QWEN38 = ("{%- if reasoning_effort not in ('xhigh', 'medium', 'low') %}{{ raise_exception('x') }}{% endif %}"
          "{%- set e = reasoning_effort | default('xhigh') %}")
QWEN4 = ("{%- set reasoning_effort = reasoning_effort | default(none) -%}"
         "{%- if reasoning_effort is not none and reasoning_effort not in ('xhigh', 'high', 'low', 'off') -%}"
         "{{- raise_exception('x') -}}{%- endif -%}"
         "{%- if enable_thinking is none -%}"
         "{%- set effort = reasoning_effort if reasoning_effort is not none else 'high' -%}{%- endif -%}")
NO_DEFAULT = "{%- if reasoning_effort not in ('xhigh', 'high', 'low') %}{{ raise_exception('x') }}{% endif %}"


@pytest.fixture(autouse=True)
def _clean_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(base_mod, "DPC_HOME", tmp_path / "dpc-home")
    _ACTIVE_SUPERVISORS.clear()
    yield
    _ACTIVE_SUPERVISORS.clear()


def _strata(tmp_path, template, **overrides):
    root = _install(tmp_path)
    (root / "tokenizer" / "chat_template.jinja").write_text(template, encoding="utf-8")
    config = {
        "type": "strata", "alias": "q", "model": "qwen", "strata_install_dir": str(root),
        "strata_base_config": "strata-base.json", "conversation_cache_mib": 10240,
        "context_window": 200000,
    }
    config.update(overrides)
    return StrataProvider("q", config), config


# --- the template's default, in both spellings ------------------------------------------


@pytest.mark.parametrize("template, expected", [
    (QWEN38, (("xhigh", "medium", "low"), "xhigh")),
    (QWEN4, (("xhigh", "high", "low", "off"), "high")),
    (NO_DEFAULT, (("xhigh", "high", "low"), None)),
])
def test_the_default_is_read_however_the_template_spells_it(template, expected):
    assert effort_dictionary_of(template) == expected


def test_a_call_with_no_word_sends_the_models_own_default_not_xhigh(tmp_path):
    p, _ = _strata(tmp_path, QWEN4)
    assert p._build_extra_body()["chat_template_kwargs"] == {"reasoning_effort": "high"}


def test_a_word_the_model_lacks_falls_to_its_default_not_to_xhigh(tmp_path):
    """Sleep's old `medium` on qwen4: the call ran at xhigh."""
    p, _ = _strata(tmp_path, QWEN4)
    assert p._build_extra_body("medium")["chat_template_kwargs"] == {"reasoning_effort": "high"}


def test_a_template_with_no_readable_default_gets_no_word_rather_than_an_invented_one(tmp_path):
    p, _ = _strata(tmp_path, NO_DEFAULT)
    assert "chat_template_kwargs" not in p._build_extra_body()
    assert "chat_template_kwargs" not in p._build_extra_body("medium")


def test_an_accepted_word_still_passes_untouched(tmp_path):
    p, _ = _strata(tmp_path, QWEN4, reasoning_effort="low")
    assert p._build_extra_body()["chat_template_kwargs"] == {"reasoning_effort": "low"}
    assert p._build_extra_body("high")["chat_template_kwargs"] == {"reasoning_effort": "high"}


def test_the_save_names_the_models_own_default_as_the_substitute(tmp_path):
    _, config = _strata(tmp_path, QWEN4, reasoning_effort="medium")
    message = reasoning_effort_error(config)
    assert message and "send high instead" in message and "xhigh instead" not in message


# --- the cap on a peer's effort ---------------------------------------------------------


@pytest.mark.parametrize("words", [
    ["xhigh", "high", "low", "off"],          # qwen4-35b, deepest first
    ["low", "high", "xhigh"],                 # the same words listed shallow first
])
def test_a_peer_never_gets_past_the_cap_whatever_order_the_template_lists(words):
    assert P2PCoordinator._lower_rung("xhigh", "low", words) == "low"
    assert P2PCoordinator._lower_rung("high", "low", words) == "low"


@pytest.mark.parametrize("words", [["xhigh", "high", "low", "off"], ["xhigh", "medium", "low"]])
def test_a_peer_asking_for_less_than_the_cap_keeps_its_word(words):
    assert P2PCoordinator._lower_rung("low", words[0], words) == "low"
    assert P2PCoordinator._lower_rung("off", "low", words) == "off"
    assert P2PCoordinator._lower_rung("low", "low", words) == "low"


# --- what the providers editor is told ---------------------------------------------------


def test_the_editor_gets_each_strata_aliass_template_words_and_default(tmp_path):
    from types import SimpleNamespace
    from dpc_client_core.service import CoreService

    _, qwen4 = _strata(tmp_path / "a", QWEN4)
    _, none = _strata(tmp_path / "b", NO_DEFAULT)
    qwen4["alias"], none["alias"] = "q4", "nd"
    out = CoreService._effort_words_by_alias(SimpleNamespace(), {"providers": [qwen4, none]})
    assert out["q4"] == {"words": ["xhigh", "high", "low", "off"], "default": "high"}
    assert out["nd"] == {"words": ["xhigh", "high", "low"], "default": None}


@pytest.mark.parametrize("case", ["no_words", "unreadable"])
def test_the_editor_is_told_why_when_a_templates_words_were_not_read(tmp_path, case):
    from types import SimpleNamespace
    from dpc_client_core.service import CoreService

    _, config = _strata(tmp_path, "{{ messages }}")
    if case == "unreadable":
        config["strata_base_config"] = "missing.json"
    out = CoreService._effort_words_by_alias(SimpleNamespace(), {"providers": [config]})
    entry = out[config["alias"]]
    assert entry["words"] is None and entry["error"]
    assert ("names no effort words" in entry["error"]) == (case == "no_words")


def test_a_peer_cap_ranks_by_depth_without_the_models_words_too():
    """Anti's review (team chat 297): with no ladder, the shared scale folded
    xhigh into high and let xhigh pass a high cap as a tie."""
    assert P2PCoordinator._lower_rung("xhigh", "high", None) == "high"
    assert P2PCoordinator._lower_rung("xhigh", "high", ["low", "medium"]) == "high"
    assert P2PCoordinator._lower_rung("medium", "high", None) == "medium"


def test_a_default_in_double_quotes_is_read_too():
    template = (NO_DEFAULT + '{%- set e = reasoning_effort | default("low") %}')
    assert effort_dictionary_of(template) == (("xhigh", "high", "low"), "low")
    other = NO_DEFAULT + '{%- set effort = reasoning_effort if reasoning_effort is not none else "high" -%}'
    assert effort_dictionary_of(other) == (("xhigh", "high", "low"), "high")
