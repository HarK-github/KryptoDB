"""Short-term conversation context: the recent-turn window and pronoun handling."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from kryptodb.core.message_text import message_text
from kryptodb.core.settings import settings

_ROLES = {"human": "user", "user": "user", "ai": "assistant", "assistant": "assistant", "agent": "assistant"}

# Words that name nobody once the conversation around them is gone
_PRONOUNS = frozenset(
    "he him his himself she her hers herself it its itself they them their theirs themselves "
    "this that these those".split()
)


@dataclass(frozen=True)
class RecentTurns:
    """The latest exchanges before the current message, oldest first."""

    turns: List[Tuple[str, str]] = field(default_factory=list)  # (role, text)
    omitted: bool = False  # True when older turns exist but did not fit

    def lines(self) -> List[str]:
        return [f"{role.capitalize()}: {text}" for role, text in self.turns]


def recent_turns(
    messages: List[Any],
    current: str = "",
    max_turns: Optional[int] = None,
    max_chars: Optional[int] = None,
) -> RecentTurns:
    """Selects what the user and assistant said recently, without tool traffic.

    A turn is a user message and the replies to it. `current` is the message being answered; it
    and everything after it are left out.
    """
    max_turns = settings.max_recent_turns if max_turns is None else max_turns
    max_chars = settings.max_recent_chars if max_chars is None else max_chars

    spoken: List[Tuple[str, str]] = []
    for message in messages:
        is_dict = isinstance(message, dict)
        role = _ROLES.get(str(message.get("role") if is_dict else getattr(message, "type", "")).lower())
        tool_calls = message.get("tool_calls") if is_dict else getattr(message, "tool_calls", None)
        text = message_text(message.get("content") if is_dict else message).strip()
        if role and text and not tool_calls:
            spoken.append((role, text))

    user_positions = [i for i, (role, _) in enumerate(spoken) if role == "user"]
    if user_positions and spoken[user_positions[-1]][1] == current.strip():
        spoken = spoken[: user_positions.pop()]

    total = len(spoken)
    if len(user_positions) > max_turns:
        spoken = spoken[user_positions[-max_turns]:] if max_turns > 0 else []

    kept: List[Tuple[str, str]] = []
    budget = max_chars
    for role, text in reversed(spoken):
        if len(text) > budget:
            if not kept and budget > 0:
                kept.append((role, text[:budget] + "…"))
            break
        kept.append((role, text))
        budget -= len(text)
    kept.reverse()
    return RecentTurns(turns=kept, omitted=len(kept) < total)


def is_pronoun(text: str) -> bool:
    """True if the whole text is a pronoun. "IT" in capitals is the department, not a pronoun."""
    word = str(text or "").strip(" .,;:!?'\"")
    return word.lower() in _PRONOUNS and word != "IT"


def names_the_speaker(text: str) -> bool:
    """True for "I", "we" and what is theirs: "my flight", "our team"."""
    first = re.match(r"\w+", str(text or "").strip().casefold())
    return bool(first) and first.group(0) in ("i", "me", "my", "mine", "myself", "we", "us", "our", "ours", "ourselves")


def replace_pronouns(text: str, references: Mapping[str, Optional[str]]) -> str:
    """Replaces each pronoun whose referent is known with the name."""
    names: Dict[str, str] = {p.lower(): name for p, name in references.items() if name}
    return re.sub(r"[^\W\d_]+", lambda m: names.get(m[0].lower(), m[0]) if is_pronoun(m[0]) else m[0], text)


def spoken_by_user(subject: str, statement: str) -> bool:
    """True if a subject the statement does not name can only be the person who says "I" in it.

    An extractor that knows the user's name may write it in place of "I".
    """
    words = re.findall(r"\w+", statement.casefold())
    refers_to_others = any(is_pronoun(w) or w in ("the", "my", "our") for w in re.findall(r"\w+", statement.replace("IT", "")))
    return bool({"i", "me"} & set(words)) and not refers_to_others and not set(re.findall(r"\w+", subject.casefold())) & set(words)


def copied_from_context(subject: str, obj: str, statement: str, context: List[str]) -> bool:
    """True if a fact repeats the earlier conversation rather than what the statement says.

    An extractor that is shown the conversation may return old facts again, which could bring
    back one that was since replaced or forgotten. Each name found only in the context must
    therefore be explained by a pronoun or a "the ..." in the statement.
    """

    def words(text: str) -> set:
        return set(re.findall(r"\w+", text.casefold()))

    # "User" stands for "I" and also labels the context lines
    said, earlier = words(statement) | {"user"}, words(" ".join(context))
    names = [obj] if words(statement) & {"my", "our", "we"} else [subject, obj]  # "my dog" explains a subject "Bruno"
    borrowed = sum(1 for name in names if not words(name) & said and words(name) <= earlier)
    references = sum(1 for word in re.findall(r"\w+", statement) if is_pronoun(word) or word.lower() == "the")
    return borrowed > references
