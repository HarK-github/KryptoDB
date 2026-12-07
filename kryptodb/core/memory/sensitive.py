"""Finds credentials, which are never stored, and health facts, which a person must approve.

In chat the model that reads the message also marks such facts (FactItem.sensitivity). These rules
apply to every write, including those no model has seen, so they look at formats and labels only.
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Iterable, List, Optional, Tuple


class Sensitivity(str, Enum):
    NONE = "none"
    CREDENTIAL = "credential"
    HEALTH = "health"
    IDENTITY = "identity"


REMOVED = "[removed]"

_SECRET = (
    r"(?:pass(?:word|code|phrase)|pwd|cvv2?|cvc|pin(?:[ _-]?(?:code|number))?|"
    r"(?:api|secret|private|access|encryption|recovery|seed)[ _-]?(?:key|token|code|phrase)|client[ _-]?secret)"
)

_KEY_FORMATS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.*?-----END [A-Z ]*PRIVATE KEY-----|.*)"
    r"|\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]+"  # JSON web token
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|glpat|xox[abpr]|hf|coa)[-_][\w-]{16,}"
    r"|\bAIza[\w-]{30,}"
    r"|(?<=://)[^\s/:@]+:[^\s/@]+(?=@)",  # user:password@host
    re.DOTALL,
)
_CARD = re.compile(r"(?<![\w.])(?:\d[ -]?){12,18}\d(?![\w])")
# "the password is hunter2", "PIN: 4821", "changed my password to x"
_LABELLED = re.compile(
    rf"\b(?P<label>{_SECRET})\b(?P<between>[^.,;:=\n]{{0,40}}?)(?P<link>\s(?:is|was|to)(?:\s+(?:now|set\s+to|still))?\s*:?\s+|\s*[:=]\s*)"
    r"(?:[\"'`\u201c\u2018](?P<quoted>[^\"'`\u201d\u2019\n]{3,})[\"'`\u201d\u2019]|(?P<value>[^\s\"'`]+))(?P<rest>[^.!?\n]*)",
    re.IGNORECASE,
)
_SECRET_RELATION = re.compile(rf"(?:^|[ _-]){_SECRET}(?:[ _-](?:is|was|value|set[ _-]to))?$", re.IGNORECASE)
_VALUE_RELATION = re.compile(r"^(?:is|was|equals|has_value|value|set_to|changed_to)$", re.IGNORECASE)

_HEALTH_RELATION = re.compile(
    r"(?:^|_)(?:medical|health|diagnos\w*|disease|illness|symptoms?|medications?|medicine|prescri\w*|allerg\w*|infected|"
    r"pregnan\w*|disabilit\w*|disorder|therapy|surgery|blood_type)(?:_|$)",
    re.IGNORECASE,
)
_IDENTITY_RELATION = re.compile(r"(?:^|_)(?:ssn|social_security\w*|passport_number|biometric\w*|fingerprint)(?:_|$)", re.IGNORECASE)


def _is_card(digits: str) -> bool:
    """Issuer range and Luhn checksum, so that order and phone numbers pass."""
    if not 13 <= len(digits) <= 19 or not re.match(r"3[0-9]|4|5[0-9]|6|2[2-7]", digits) or len(set(digits)) == 1:
        return False
    total = 0
    for i, d in enumerate(map(int, reversed(digits))):
        total += d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2)
    return total % 10 == 0


def _labelled_secret(match: "re.Match[str]") -> Optional[Tuple[int, int]]:
    """Tells "password is hunter2" from "password is stored in Vault" and "password is required"."""
    if match["quoted"]:
        return match.span("quoted")
    value = match["value"].rstrip(".,;:!?)")
    end = match.start("value") + len(value)
    if len(value) >= 3 and re.search(r"\d|[^\w\s-]|[a-z][A-Z]", value):
        return match.start("value"), end
    # A plain word is taken for the password itself if the sentence ends there. Too strict is the safe side.
    ends_there = not match["rest"].strip() and not match["link"].strip().lower() == "to"
    about_it = not match["between"].strip() or re.match(r"\s+(?:for|of|on|to)\s", match["between"])
    is_word = len(value) >= 4 and not value.lower().endswith("ed") and "pin" not in match["label"].lower()
    return (match.start("value"), end) if ends_there and about_it and is_word else None


def _secret_spans(text: str) -> List[Tuple[int, int]]:
    spans = [m.span() for m in _KEY_FORMATS.finditer(text)]
    spans += [m.span() for m in _CARD.finditer(text) if _is_card(re.sub(r"\D", "", m[0]))]
    spans += [span for m in _LABELLED.finditer(text) if (span := _labelled_secret(m))]
    merged: List[Tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def contains_credential(text: Any) -> bool:
    return bool(_secret_spans(str(text or "")))


def credentials_in(text: str) -> List[str]:
    return [text[start:end] for start, end in _secret_spans(text)]


def without_credentials(text: str) -> str:
    """The text with every credential replaced."""
    for start, end in reversed(_secret_spans(text)):
        text = text[:start] + REMOVED + text[end:]
    return text


def classify(
    subject: str, predicate: str, obj: str, texts: Iterable[Optional[str]] = (), marked: Any = None
) -> Sensitivity:
    """`marked` is what the model that read the message said. The rules can only make it stricter."""
    relation = re.sub(r"[\s-]+", "_", predicate.strip())
    if (
        str(getattr(marked, "value", marked)) == Sensitivity.CREDENTIAL.value
        or _SECRET_RELATION.search(relation)
        or (_SECRET_RELATION.search(subject.strip()) and _VALUE_RELATION.match(relation))
        or any(contains_credential(t) for t in (subject, obj, *texts))
    ):
        return Sensitivity.CREDENTIAL
    if relation.upper() in ("IS", "WAS"):  # "Dana IS allergic to peanuts": the relation is in the object
        relation = "_".join([relation, *obj.split()[:1]])
    if _HEALTH_RELATION.search(relation):
        return Sensitivity.HEALTH
    if _IDENTITY_RELATION.search(relation):
        return Sensitivity.IDENTITY
    try:
        return Sensitivity(getattr(marked, "value", marked) or "none")
    except ValueError:
        return Sensitivity.NONE
