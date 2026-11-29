"""The language of sung lyrics, for acestep.cpp's `vocal_language` when the person names none
(`runner.vocal_language_for`). It answers a code of `job_schemas.ACESTEP_VOCAL_LANGUAGES` or None, and a wrong
language is worse than none, so every step needs its own evidence.

**From the text** (`of_text`; bracketed tags and stamps do not count, nor do texts under `_SHARE` in one script):

- a script only one listed language writes names it (Greek, Hebrew, Thai, Hangul, Tamil, Telugu, Gurmukhi); kana
  is Japanese; Han alone is `zh`, or `yue` with Cantonese-only characters (Cantonese written as standard Chinese
  cannot be told apart and reads as `zh`); Bengali script is `bn` without the Assamese letters;
- Arabic script and Devanagari: the letters or words only one of them has;
- Cyrillic: `sr`, `uk`, `ru` by the letters of their own; else `ru`, `uk` or `bg` by words only one of the three
  writes (Russian text without ы, э and e-diaeresis is found this way). A letter outside a language's alphabet rules it out (Kazakh, Belarusian, Mongolian and more);
- Latin: letters only one language writes (Azerbaijani, Icelandic, Vietnamese), else the function-word lists of
  `stopwordsiso` (a core dependency): enough different words, a clear lead over every other list, and no letter the
  language does not write. Lists of languages acestep.cpp does not take (Afrikaans, Slovene, Galician and more)
  compete too, so their texts are not named after a neighbour. Indonesian and Malay need a word the other does not
  use. Croatian is never named: its list cannot be told
  from Serbian or Bosnian written in Latin letters.

The thresholds are CC's, tried on short made-up lines, not on a corpus. A few words, a mix of two languages and
romanized text give None. `lyrics_prep` has its own, coarser reading (`language.detected`) for the stress
dictionary only.

**From a stored lyrics record** (`of_record`): its text, else the `language` the record carries (an LRC `[la:]`
tag, an ID3 SYLT code, a transcription that reported one), dropped when its script is not the text's.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional

from . import job_schemas as js

logger = logging.getLogger(__name__)

# The least share of a text's letters in one script; below it the text is taken for a mix.
_SHARE = 0.9
# Latin word lists: different words of the winner, the share of the text's words they cover, and the lead of its
# score over the next list's (a word counts 1 / the number of lists that hold it).
_MIN_WORDS = 3
_MIN_COVER = 0.3
_LEAD = 1.5

_BRACKETED = re.compile(r"\[[^\[\]]*\]")

_SCRIPT_RANGES = (
    ("latin", ((0x41, 0x24F), (0x259, 0x259), (0x1E00, 0x1EFF))),
    ("greek", ((0x370, 0x3FF), (0x1F00, 0x1FFF))),
    ("cyrillic", ((0x400, 0x52F),)),
    ("hebrew", ((0x590, 0x5FF),)),
    ("arabic", ((0x600, 0x6FF), (0x750, 0x77F), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF))),
    ("devanagari", ((0x900, 0x97F),)),
    ("bengali", ((0x980, 0x9FF),)),
    ("gurmukhi", ((0xA00, 0xA7F),)),
    ("tamil", ((0xB80, 0xBFF),)),
    ("telugu", ((0xC00, 0xC7F),)),
    ("thai", ((0xE00, 0xE7F),)),
    ("hangul", ((0x1100, 0x11FF), (0x3130, 0x318F), (0xAC00, 0xD7AF))),
    ("kana", ((0x3040, 0x30FF), (0x31F0, 0x31FF), (0xFF66, 0xFF9F))),
    ("han", ((0x3400, 0x4DBF), (0x4E00, 0x9FFF))),
)
_ONE_LANGUAGE_SCRIPTS = {"greek": "el", "hebrew": "he", "thai": "th", "hangul": "ko", "tamil": "ta",
                         "telugu": "te", "gurmukhi": "pa"}
_YIDDISH_ONLY = frozenset("װױײ")
_CANTONESE_ONLY = frozenset("嘅咗哋喺唔啲冇嚟嗰佢")
_ASSAMESE_ONLY = frozenset("ৰৱ")

_CYRILLIC_ALPHABETS = {
    "ru": frozenset("абвгдеёжзийклмнопрстуфхцчшщъыьэюя"),
    "uk": frozenset("абвгґдеєжзиіїйклмнопрстуфхцчшщьюя"),
    "bg": frozenset("абвгдежзийклмнопрстуфхцчшщъьюя"),
    "sr": frozenset("абвгдђежзијклљмнњопрстћуфхцчџш"),
}
# Letters no other of the four writes (Macedonian shares the rest of Serbian's, so only these two count).
_CYRILLIC_OWN = (("sr", frozenset("ђћ")), ("uk", frozenset("єїґ")), ("ru", frozenset("ыэё")))

# Words one of the three lists has that its neighbours do not write: one is enough where the lists find too little.
# "мне" is not here (Belarusian writes it too), nor "она" (Serbian and Macedonian do).
_RUSSIAN_WORDS = frozenset("что чтобы меня тебя тобой мной когда только очень теперь если его ее её".split())
# Words stopwordsiso lists for Russian that Serbian and Macedonian write too; it has no list of theirs to say so.
_ALSO_SOUTH_SLAVIC = frozenset("о она они оно".split())
_UKRAINIAN_WORDS = frozenset("що щоб мені тобі ти але якщо".split())
# Indonesian and Malay share nearly all their listed words, so only these name either.
_INDONESIAN_WORDS = frozenset("karena bisa nggak gak enggak banget bilang".split())
_MALAY_WORDS = frozenset("kerana awak korang beritahu".split())

_LATIN_LETTERS = "abcdefghijklmnopqrstuvwxyz"
# What each listed Latin language writes beyond a-z (loan letters included); a text with any other letter is not it.
_LATIN_EXTRA = {
    "en": "é", "de": "äöüß", "nl": "áéíóúàèëïöü", "fr": "àâæçéèêëîïôœùûüÿ", "es": "áéíñóúü", "it": "àèéìíîòóùú",
    "pt": "àáâãçéêíóôõúü", "ca": "àçéèíïòóúü", "ro": "ăâîșşțţ", "pl": "ąćęłńóśźż", "cs": "áčďéěíňóřšťúůýž",
    "sk": "áäčďéíĺľňóôŕšťúýž", "hu": "áéíóöőúüű", "sv": "åäöé", "da": "æøåé", "no": "æøåéòóô", "fi": "äöåšž",
    "tr": "çğıöşüâîû", "lt": "ąčęėįšųūž", "id": "é", "ms": "é", "sw": "", "tl": "ñ", "la": "",
    "vi": "àáâãèéêìíòóôõùúýăđĩũơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ",
}
_OTHER_LATIN_LISTS = ("af", "br", "eo", "et", "eu", "ga", "gl", "ha", "hr", "ku", "lv", "sl", "so", "st", "yo", "zu")

# ISO 639-2 codes (an ID3 SYLT or USLT language) of the listed languages.
_THREE_LETTER = {
    "ara": "ar", "aze": "az", "bul": "bg", "ben": "bn", "cat": "ca", "ces": "cs", "cze": "cs", "dan": "da",
    "deu": "de", "ger": "de", "ell": "el", "gre": "el", "eng": "en", "spa": "es", "fas": "fa", "per": "fa",
    "fin": "fi", "fra": "fr", "fre": "fr", "heb": "he", "hin": "hi", "hrv": "hr", "hat": "ht", "hun": "hu",
    "ind": "id", "isl": "is", "ice": "is", "ita": "it", "jpn": "ja", "kor": "ko", "lat": "la", "lit": "lt",
    "msa": "ms", "may": "ms", "nep": "ne", "nld": "nl", "dut": "nl", "nor": "no", "pan": "pa", "pol": "pl",
    "por": "pt", "ron": "ro", "rum": "ro", "rus": "ru", "san": "sa", "slk": "sk", "slo": "sk", "srp": "sr",
    "swe": "sv", "swa": "sw", "tam": "ta", "tel": "te", "tha": "th", "tgl": "tl", "tur": "tr", "ukr": "uk",
    "urd": "ur", "vie": "vi", "zho": "zh", "chi": "zh",
}
_CODE_SCRIPTS = {
    "ru": ("cyrillic",), "uk": ("cyrillic",), "bg": ("cyrillic",), "sr": ("cyrillic", "latin"),
    "az": ("latin", "cyrillic", "arabic"), "ar": ("arabic",), "fa": ("arabic",), "ur": ("arabic",),
    "el": ("greek",), "he": ("hebrew",), "th": ("thai",), "ko": ("hangul", "han"), "ta": ("tamil",),
    "te": ("telugu",), "pa": ("gurmukhi", "arabic"), "bn": ("bengali",), "hi": ("devanagari",),
    "ne": ("devanagari",), "sa": ("devanagari",), "ja": ("kana", "han"), "zh": ("han",), "yue": ("han",),
}


@lru_cache(maxsize=1)
def _word_lists() -> Dict[str, FrozenSet[str]]:
    """`stopwordsiso`'s lists, read from its JSON as `dpc_agent/bm25_index.py` does (its own import needs
    pkg_resources); {} when the file is not there, and then no language is named from words."""
    spec = importlib.util.find_spec("stopwordsiso")
    if spec and spec.submodule_search_locations:
        path = Path(spec.submodule_search_locations[0]) / "stopwords-iso.json"
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return {lang: frozenset(unicodedata.normalize("NFC", w) for w in words) for lang, words in data.items()}
    logger.warning("music: stopwordsiso's lists are missing; lyrics in a shared script are given no language")
    return {}


def _script(ch: str) -> str:
    code = ord(ch)
    for name, ranges in _SCRIPT_RANGES:
        if any(a <= code <= b for a, b in ranges):
            return name
    return "other"


def _sung(text: str) -> str:
    # NFC: a decomposed letter is one letter again. A capital dotted I lowers to two characters; it stays "i".
    return unicodedata.normalize("NFC", _BRACKETED.sub(" ", text)).replace("İ", "i")


def _words(sung: str) -> List[str]:
    """Runs of letters with their combining marks, lower case (an apostrophe ends a word)."""
    out, word = [], []
    for ch in sung.lower():
        if unicodedata.category(ch)[0] in "LM":
            word.append(ch)
        elif word:
            out.append("".join(word))
            word = []
    if word:
        out.append("".join(word))
    return out


def _dominant_script(sung: str) -> Optional[str]:
    scripts = Counter(_script(c) for c in sung if c.isalpha())
    total = sum(scripts.values())
    if not total:
        return None
    if scripts["kana"] and scripts["kana"] + scripts["han"] >= _SHARE * total:
        return "kana"
    name, count = scripts.most_common(1)[0]
    return name if count >= _SHARE * total else None


def _cyrillic(letters: FrozenSet[str], words: List[str]) -> Optional[str]:
    used = frozenset(c for c in letters if _script(c) == "cyrillic")
    fits = [lang for lang, alphabet in _CYRILLIC_ALPHABETS.items() if used <= alphabet]
    for lang, own in _CYRILLIC_OWN:
        if lang in fits and used & own:
            return lang
    lists = _word_lists()
    three = ("ru", "uk", "bg")
    found = set(words)
    hits = {lang: len((found - _ALSO_SOUTH_SLAVIC) & (lists.get(lang, frozenset()) - frozenset().union(
        *(lists.get(other, frozenset()) for other in three if other != lang)))) for lang in three}
    # Ukrainian text often has none of its three own letters: the dotted i, which the other three lack, with a word
    # only Ukrainian writes.
    if "uk" in fits and "і" in used and (hits["uk"] or found & _UKRAINIAN_WORDS):
        return "uk"
    if "ru" in fits and found & _RUSSIAN_WORDS and not hits["uk"] and not hits["bg"]:
        return "ru"
    best, second = sorted(three, key=lambda lang: hits[lang], reverse=True)[:2]
    # Two words only this list has, twice what the next one finds: Macedonian, Belarusian and the others share
    # single words with Russian.
    return best if best in fits and hits[best] >= 2 and hits[best] >= 2 * hits[second] + 1 else None


def _latin(letters: FrozenSet[str], words: List[str]) -> Optional[str]:
    used = frozenset(c for c in letters if _script(c) == "latin")
    if "ə" in used:
        return "az"
    if "þ" in used:
        return "is"
    if used & frozenset("ơư"):
        return "vi"
    lists = {lang: words_ for lang, words_ in _word_lists().items()
             if lang in _LATIN_EXTRA or lang in _OTHER_LATIN_LISTS}
    if not words or not lists:
        return None
    found = set(words)
    weight = {w: 1.0 / sum(1 for known in lists.values() if w in known) for w in found
              if any(w in known for known in lists.values())}
    scores = {lang: sum(weight[w] for w in found & known) for lang, known in lists.items()
              if lang not in _LATIN_EXTRA or used <= frozenset(_LATIN_LETTERS + _LATIN_EXTRA[lang])}
    if not scores:
        return None
    ranked = sorted(scores, key=lambda lang: scores[lang], reverse=True)
    best = ranked[0]
    second = scores[ranked[1]] if len(ranked) > 1 else 0.0
    known = lists[best]
    if best in ("id", "ms"):
        indonesian, malay = bool(found & _INDONESIAN_WORDS), bool(found & _MALAY_WORDS)
        if indonesian == malay or sum(1 for w in words if w in lists[best]) < _MIN_COVER * len(words):
            return None
        return "id" if indonesian else "ms"
    # Against the next list alone: the winner needs words of its own (Malay and Indonesian, Danish and Norwegian
    # share most), and many words only the next one has mean a mix of two languages.
    next_known = lists[ranked[1]] if len(ranked) > 1 else frozenset()
    own, others = len(found & (known - next_known)), len(found & (next_known - known))
    if own < 2 or own < 2 * others + 1:
        return None
    if (best not in _LATIN_EXTRA or len(found & known) < _MIN_WORDS
            or sum(1 for w in words if w in known) < _MIN_COVER * len(words)
            or scores[best] < _LEAD * second):
        return None
    return best


def of_text(text: str) -> Optional[str]:
    """The code of the language `text` is written in, or None when it cannot be told (module docstring)."""
    sung = _sung(text)
    script = _dominant_script(sung)
    if script is None:
        return None
    letters = frozenset(c for c in sung.lower() if c.isalpha())
    words = _words(sung)
    if script in _ONE_LANGUAGE_SCRIPTS:
        return None if script == "hebrew" and letters & _YIDDISH_ONLY else _ONE_LANGUAGE_SCRIPTS[script]
    if script == "kana":
        return "ja"
    if script == "han":
        return "yue" if letters & _CANTONESE_ONLY else "zh"
    if script == "bengali":
        return None if letters & _ASSAMESE_ONLY else "bn"
    if script == "arabic":
        urdu, persian = letters & frozenset("ٹڈڑںے"), letters & frozenset("پچژگ")
        # Pashto, Sorani Kurdish, Sindhi and Uyghur have letters of their own and are not in the list.
        if letters & frozenset("ټډړښځڅڵڕێۆڻڄڃۈۋې"):
            return None
        if urdu:
            return "ur"
        if persian:
            return "fa"
        return "ar" if letters & frozenset("ةإأ") else None
    if script == "devanagari":
        found = set(words)
        hindi = found & {"है", "हैं", "नहीं", "मैं", "में"}
        other = found & {"छ", "छु", "छन्", "आहे", "आहेत", "नाही"}      # Nepali, Marathi
        return "hi" if hindi and not other else None
    if script == "cyrillic":
        return _cyrillic(letters, words)
    if script == "latin":
        return _latin(letters, words)
    return None


def code_of(language: Any) -> Optional[str]:
    """A recorded language (`en`, `en-US`, `eng`) as a code acestep.cpp lists, or None (`unknown` is none)."""
    if not isinstance(language, str):
        return None
    primary = re.split(r"[-_]", language.strip().lower(), maxsplit=1)[0]
    code = _THREE_LETTER.get(primary, primary)
    return code if code in js.ACESTEP_VOCAL_LANGUAGES and code != js.VOCAL_LANGUAGE_UNKNOWN else None


def of_record(record: Optional[Mapping[str, Any]]) -> Optional[str]:
    """The language of a stored lyrics record (`mp.lyrics/1`): its text's, else the `language` it carries when
    that language writes the script the text is in."""
    if not isinstance(record, Mapping):
        return None
    lines = record.get("lines")
    text = "\n".join(str(l.get("text") or "") for l in lines or [] if isinstance(l, Mapping))
    told = of_text(text)
    if told:
        return told
    code = code_of(record.get("language"))
    script = _dominant_script(_sung(text))
    if code is None or (text.strip() and script not in _CODE_SCRIPTS.get(code, ("latin",))):
        return None
    return code
