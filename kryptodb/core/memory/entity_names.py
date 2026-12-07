"""Rules for comparing entity names, without a model or a database.

same_by_rule() is strict enough to act on. similarity() only suggests names worth a closer look.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import FrozenSet, List, Optional, Tuple

# Legal forms that can be left out of a company's name, by the form they are short for
_COMPANY_ENDINGS = {
    "inc": "inc", "incorporated": "inc", "corp": "corp", "corporation": "corp", "ltd": "ltd", "limited": "ltd",
    "llc": "llc", "llp": "llp", "plc": "plc", "gmbh": "gmbh", "pvt": "ltd",
}
_SMALL_WORDS = frozenset({"a", "an", "and", "for", "in", "of", "on", "the", "to"})
_SPEAKER = frozenset({"i", "me", "myself", "we", "ourselves"})

SPELLING_THRESHOLD = 0.80
MEANING_THRESHOLD = 0.70  # cosine similarity; "Acme"/"Acme Inc." score 0.79, "MySQL"/"PostgreSQL" 0.55
_MAX_NAME_WORDS = 6


def normalize_entity_name(name: str) -> str:
    """The name without differences in case, spacing or Unicode form."""
    return " ".join(unicodedata.normalize("NFKC", str(name or "")).split()).casefold()


def is_speaker(name: str) -> bool:
    """True for "I", "me" and "we", which stand for the user. Not "us", which may be the country."""
    return normalize_entity_name(name) in _SPEAKER


def _split_company_ending(words: List[str]) -> Tuple[List[str], Optional[str]]:
    ending = None
    while len(words) > 1 and words[-1].rstrip(".,") in _COMPANY_ENDINGS:
        ending = _COMPANY_ENDINGS[words[-1].rstrip(".,")]
        words = words[:-1]
    if ending:
        words = [*words[:-1], words[-1].rstrip(",")]
    return words, ending


def _words(name: str) -> Tuple[List[str], Optional[str]]:
    text = " ".join(unicodedata.normalize("NFKC", str(name or "")).split())
    parts = text.split(" ")
    # "The Who" is a name of its own, so a capitalised article before a single word stays
    is_title = len(parts) == 2 and parts[0] == "The" and parts[1][:1].isupper()
    if len(parts) > 1 and (parts[0].lower() == "the" or parts[0] in ("a", "an")) and not is_title:
        text = " ".join(parts[1:])
    text = re.sub(r"(?<=\w)[-_‐-–](?=\w)", " ", text)
    return _split_company_ending(text.casefold().split())


def name_key(name: str) -> str:
    """The name without articles, hyphens and company endings. Equal keys suggest the same thing."""
    return " ".join(_words(name)[0])


def same_by_rule(a: str, b: str) -> bool:
    """True if the names differ only in ways that never change what is meant."""
    if normalize_entity_name(a) == normalize_entity_name(b):
        return True
    (words_a, ending_a), (words_b, ending_b) = _words(a), _words(b)
    # "Acme Inc." and "Acme Ltd." may be two companies
    return bool(words_a) and words_a == words_b and (not ending_a or not ending_b or ending_a == ending_b)


def versions(name: str) -> FrozenSet[str]:
    """Numbers that tell variants apart: {"1.31"} for "Kubernetes 1.31", {"3"} for "Stripe-v3".

    Digits between letters, as in "K8s", are part of the word and not a version.
    """
    found = set()
    for word in name_key(name).split():
        if _numeronym(word):
            continue
        found.update(n.strip(".") for n in re.findall(r"\d+(?:\.\d+)*", word))
    return frozenset(found)


def _numeronym(word: str) -> Optional[Tuple[str, int, str]]:
    m = re.fullmatch(r"([^\W\d_]+)(\d{1,2})([^\W\d_]+)", word)
    return (m[1], int(m[2]), m[3]) if m else None


def _without_versions(name: str) -> List[str]:
    words = name_key(name).split()
    return [w for w in words if not re.fullmatch(r"v?\d[\d.]*", w)] or words


def may_be_same(name: str, known: str) -> bool:
    """False if their version numbers rule out that `name` can be stored as `known`.

    A name without a version may mean a known one with it ("K8s", "Kubernetes 1.31"). The other way
    round the version would be lost.
    """
    return not versions(name) or versions(name) == versions(known)


def is_short_form(short: str, full: str) -> bool:
    """True for initials ("AWS", "Amazon Web Services") and letter counts ("K8s", "Kubernetes")."""
    word = name_key(short).replace(".", "")
    if " " in word:
        return False
    full_words = _without_versions(full)
    count = _numeronym(word)
    if count:
        start, skipped, end = count
        return any(
            len(w) == len(start) + skipped + len(end) and w.startswith(start) and w.endswith(end) for w in full_words
        )
    if len(word) < 2 or not word.isalpha() or len(full_words) < 2:
        return False
    return word in (
        "".join(w[0] for w in full_words),
        "".join(w[0] for w in full_words if w not in _SMALL_WORDS),
    )


def is_part_of(part: str, whole: str) -> bool:
    """True if a name is only some of the words of a longer one: "Bob" of "Bob Smith"."""
    part_words, whole_words = set(name_key(part).split()), set(name_key(whole).split())
    return bool(part_words) and part_words < whole_words


def fuller_name(a: str, b: str) -> str:
    """Which of two names for the same thing says more; `a` if neither does."""
    if is_part_of(a, b) or is_short_form(a, b):
        return b
    if is_part_of(b, a) or is_short_form(b, a):
        return a
    return b if len(name_key(b).split()) > len(name_key(a).split()) else a


def names_something(text: str) -> bool:
    """False for values and notes, such as "under 45ms", "2026-12-07" or a whole sentence."""
    words = text.split()
    if not words or len(words) > _MAX_NAME_WORDS or re.search(r"[@\n]|://", text):
        return False
    if re.match(r"\W*\d", text) and not _numeronym(words[0].casefold()):
        return False
    return any(len(re.sub(r"[\W\d_]", "", w)) >= 2 for w in words)


@dataclass(frozen=True)
class Similarity:
    score: float
    reason: str  # "short form", "part of the name", "spelling", "shared surname" or "meaning"


def similarity(name: str, known: str, meaning: Optional[float] = None, rare_ending: bool = False) -> Optional[Similarity]:
    """Why two names might mean the same, or None. This is a reason to look closer, never to merge.

    `meaning` is the cosine similarity from an embedding model, if there is one. `rare_ending` says
    that few known names end in the same word, so sharing it means something ("Aldrin", not "Service").
    """
    if not may_be_same(name, known):
        return None
    if is_short_form(name, known) or is_short_form(known, name):
        return Similarity(0.95, "short form")
    if is_part_of(name, known) or (is_part_of(known, name) and not versions(name)):
        return Similarity(0.90, "part of the name")
    a, b = _without_versions(name), _without_versions(known)
    spelling = SequenceMatcher(None, " ".join(a), " ".join(b)).ratio()
    if min(len(a), len(b)) == 1 < max(len(a), len(b)):  # "Harshi" and "Harshit Kandpal"
        (single,), several = sorted((a, b), key=len)
        if len(single) >= 4:
            spelling = max(spelling, *(SequenceMatcher(None, single, w).ratio() for w in several))
    if spelling >= SPELLING_THRESHOLD:
        return Similarity(spelling, "spelling")
    if meaning is not None and meaning >= MEANING_THRESHOLD:
        return Similarity(meaning, "meaning")
    if rare_ending and len(a) > 1 and len(b) > 1 and a[-1] == b[-1] and len(a[-1]) >= 4:
        return Similarity(0.5, "shared surname")
    return None
