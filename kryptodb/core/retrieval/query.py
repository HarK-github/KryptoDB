"""Word lists and checks for questions, without LLM calls."""

from __future__ import annotations

import re
from typing import Set

STOP_WORDS: Set[str] = {
    "a", "an", "the", "is", "are", "was", "were", "and", "or", "to", "in", "on", "at",
    "by", "for", "with", "about", "against", "between", "into", "through", "during",
    "before", "after", "above", "below", "from", "up", "down", "out", "off", "over",
    "under", "again", "further", "then", "once", "here", "there", "when", "where",
    "why", "how", "all", "any", "both", "each", "few", "more", "most", "other", "some",
    "such", "no", "nor", "not", "only", "own", "same", "so", "than", "too", "very",
    "can", "will", "just", "should", "now", "what", "which", "who", "whom", "this",
    "that", "these", "those", "am", "been", "being", "have", "has", "had", "having",
    "do", "does", "did", "doing", "tell", "me", "find", "get", "show"
}

_RETROSPECTIVE_PATTERN = re.compile(
    r"\b(?:before|previously|used to|prior|history|historical|earlier|past|formerly)\b",
    re.IGNORECASE,
)


def is_retrospective_query(query: str) -> bool:
    """True when the query asks about past state, so superseded facts are relevant."""
    return bool(_RETROSPECTIVE_PATTERN.search(query or ""))
