"""Stateful, graph-aware delta extraction engine with temporal reasoning.

Decomposes conversational turns into state mutations (ADD, SUPERSEDE, CORRECT,
RETRACT, TEMPORAL_SHIFT, PLAN, CONFIRM_COMPLETION) conditioned on prior entity state.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pydantic import BaseModel, Field

from kryptodb.core.memory.conversation import copied_from_context, spoken_by_user
from kryptodb.core.memory.predicates import ALSO_KNOWN_AS, predicate_registry
from kryptodb.core.memory.sensitive import Sensitivity
from kryptodb.core.retrieval.time_range import describe_calendar, local_now

logger = logging.getLogger("kryptodb.core.memory.delta_extractor")


class DeltaAction(str, Enum):
    ADD = "ADD"
    SUPERSEDE = "SUPERSEDE"
    CORRECT = "CORRECT"
    RETRACT = "RETRACT"
    TEMPORAL_SHIFT = "TEMPORAL_SHIFT"
    PLAN = "PLAN"
    CONFIRM_COMPLETION = "CONFIRM_COMPLETION"


class FactItem(BaseModel):
    """Structured Fact schema representation."""
    subject: str = Field(description="Subject entity identifier")
    predicate: str = Field(description="Relationship or predicate type")
    obj: str = Field(description="Target object entity or attribute value")
    scope: Optional[str] = Field(default="GLOBAL", description="Authorization/partition scope")
    description: Optional[str] = Field(default=None, description="Optional textual description")
    quote: Optional[str] = Field(default=None, description="Verbatim quotation substring from user text")
    confidence: float = Field(default=1.0, description="Confidence score in [0.0, 1.0]")
    same_entity: bool = Field(
        default=False,
        description="True only if the text says that subject and object are two names for one and the same person or thing",
    )
    sensitivity: Sensitivity = Field(
        default=Sensitivity.NONE,
        description=(
            "credential: the object is a password, PIN, key or card number. health: about the physical or mental health, "
            "treatment, allergies or pregnancy of a person. identity: a government ID number or biometric data. none: anything else"
        ),
    )
    replaces: Optional[int] = Field(
        default=None, description="Number of the known fact that stopped being true because of this one; null if none did"
    )
    replaces_because: Optional[str] = Field(
        default=None, description="With replaces: the words of the text, copied exactly, that say that something changed"
    )


class FactExtractionPatch(BaseModel):
    """Container schema for extracted candidate facts."""
    facts: List[FactItem] = Field(default_factory=list, description="List of extracted candidate facts")


class ScopeSelectionError(ValueError):
    """Raised when automatic routing cannot pick a write scope without guessing."""


def is_auto_scope(scope: Optional[str]) -> bool:
    """True when the caller asked for automatic routing instead of naming a scope."""
    return not scope or scope.strip().upper() in ("", "AUTO", "*")


def resolve_scope_for_content(
    content: str,
    agent_id: str = "agent-1",
    default_scope: str = "AUTO",
    allowed_scopes: Optional[Iterable[str]] = None,
) -> str:
    """Infers the target scope from content.

    With allowed_scopes, the result is always one of them ("*" allows any) and an ambiguous
    choice raises ScopeSelectionError. Without it, no authorization is applied.
    """
    if default_scope and default_scope not in ("AUTO", "GLOBAL", "*"):
        return default_scope

    proj_match = re.search(r"\bproject\s+([a-zA-Z0-9_-]+)\b", content, re.IGNORECASE)
    project_scope = f"PROJECT:{proj_match.group(1).lower()}" if proj_match else None

    if allowed_scopes is None:
        return project_scope or "GLOBAL"

    allowed = sorted(allowed_scopes)
    if "*" in allowed:
        return project_scope or "default"
    if project_scope:
        for scope in allowed:
            if scope.casefold() == project_scope.casefold():
                return scope

    mentioned = []
    for scope in allowed:
        name_words = [w for w in re.split(r"[^a-zA-Z0-9]+", scope.split(":")[-1]) if w]
        if name_words and re.search(r"\b" + r"[\s_-]+".join(map(re.escape, name_words)) + r"\b", content, re.IGNORECASE):
            mentioned.append(scope)
    if len(mentioned) == 1:
        return mentioned[0]
    if not mentioned:
        if "default" in allowed:
            return "default"
        if len(allowed) == 1:
            return allowed[0]
    raise ScopeSelectionError(
        f"Choose a scope for this memory. Available: {', '.join(mentioned or allowed) or 'none'}"
    )


class ProposedMutation(BaseModel):
    action: DeltaAction = Field(default=DeltaAction.ADD, description="Delta operation type")
    subject: str = Field(description="Subject entity")
    predicate: str = Field(description="Canonical predicate")
    obj: str = Field(description="New object value")
    old_obj: Optional[str] = Field(default=None, description="Previous object value being superseded or modified")
    scope: str = Field(default="GLOBAL", description="Partition scope")
    description: Optional[str] = Field(default=None, description="Human-readable fact description")
    quote: Optional[str] = Field(default=None, description="Verbatim quote span from user message")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    supersedes_fact_id: Optional[str] = Field(default=None, description="Fact ID to supersede if known")
    sensitivity: Sensitivity = Sensitivity.NONE
    metadata: Dict[str, Any] = Field(default_factory=dict)

    def to_fact_dict(self) -> Dict[str, Any]:
        """Converts mutation to dictionary compatible with graph memory tools."""
        return {
            "subject": self.subject,
            "predicate": predicate_registry.normalize(self.predicate),
            "obj": self.obj,
            "scope": self.scope,
            "description": self.description or f"{self.subject} {self.predicate} {self.obj}",
            "quote": self.quote,
            "confidence": self.confidence,
            "action": self.action.value,
            "old_obj": self.old_obj,
            "supersedes_fact_id": self.supersedes_fact_id,
            "sensitivity": self.sensitivity.value,
            "metadata": self.metadata,
        }


MONTH_NAMES = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December"
}

MONTH_MAP = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}


def parse_flexible_date(date_str: str) -> Optional[datetime]:
    """Parses dates in formats like 'November 14', 'November 14, 2026', '2026-11-14'."""
    clean = date_str.strip().lower()

    try:
        # ISO format YYYY-MM-DD
        iso_match = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", clean)
        if iso_match:
            y, m, d = int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3))
            return datetime(y, m, d, tzinfo=timezone.utc)

        # Named month: e.g. "November 14" or "November 14, 2026"
        month_pattern = r"^([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?$"
        m = re.match(month_pattern, clean)
        if m:
            m_name = m.group(1)
            day = int(m.group(2))
            year = int(m.group(3)) if m.group(3) else datetime.now(timezone.utc).year
            if m_name in MONTH_MAP:
                return datetime(year, MONTH_MAP[m_name], day, tzinfo=timezone.utc)
    except ValueError:
        return None

    return None


def shift_date_string(base_date_str: str, days_delta: int) -> str:
    """Shifts a date string by days_delta and formats it cleanly."""
    parsed = parse_flexible_date(base_date_str)
    if not parsed:
        return f"{base_date_str} + {days_delta} days"

    new_date = parsed + timedelta(days=days_delta)
    m_name = MONTH_NAMES[new_date.month]
    has_year = bool(re.search(r"\b\d{4}\b", base_date_str))
    if has_year or new_date.year != parsed.year:
        return f"{m_name} {new_date.day}, {new_date.year}"
    return f"{m_name} {new_date.day}"


def _match_registered_predicate(clause: str) -> Optional[Tuple[str, str, str]]:
    """Parses "<subject> <verb phrase> <object>" for any verb-like predicate in the registry."""
    phrases = []
    for entry in predicate_registry.list_predicates():
        words = entry["name"].lower().split("_")
        is_verb = words[-1] in _PREPOSITIONS if len(words) > 1 else words[0].endswith(("s", "ed"))
        if is_verb:
            phrases.append((r"\s+".join(map(re.escape, words)), entry["name"]))
    phrases.sort(key=lambda item: len(item[0]), reverse=True)
    for phrase, name in phrases:
        m = re.match(
            rf"^(?P<subject>[\w.\- ]+?)(?:\s+(?:is|are|was|were|has|have))?(?:\s+(?:an?|the))?\s+{phrase}\s+(?P<object>.+?)[.!]?$",
            clause,
            re.IGNORECASE,
        )
        if m:
            return m["subject"].strip(), predicate_registry.normalize(name), m["object"].strip()
    return None


_PREPOSITIONS = frozenset({"by", "for", "in", "of", "on", "to", "with"})

# What a model may call "Bob moved to Berlin" instead of LIVES_IN
_MISREAD_MOVES = frozenset({"MOVED_TO", "RELOCATED_TO", "RUNS", "USES"})


def _is_change_of_home(fact: Dict[str, Any], homes: List[Dict[str, Any]]) -> bool:
    """True if someone with a known home is said to have moved, whatever the model called it.

    Without LIVES_IN the new home would not replace the old one.
    """
    subject = str(fact.get("subject") or "").casefold()
    return (
        fact.get("predicate") in _MISREAD_MOVES
        and bool(re.search(r"\b(?:moved|relocated)\b", str(fact.get("quote") or ""), re.IGNORECASE))
        and any(str(home.get("subject") or "").casefold() == subject for home in homes)
    )


def _full_quote(quote: str, text: str) -> str:
    """Puts back the words a model left out of a quote ("I use ... Postgres", "I use Postgres").

    Returns the quote unchanged if its words are not all in the text in this order; the write policy then refuses it.
    """
    wanted = re.findall(r"\w+", quote.casefold())
    if quote.strip() in text or len(wanted) < 2:
        return quote
    found: List[Any] = []
    for word in re.finditer(r"\w+", text):
        if len(found) < len(wanted) and word.group(0).casefold() == wanted[len(found)]:
            found.append(word)
    return text[found[0].start():found[-1].end()] if len(found) == len(wanted) else quote


def _read_relations(fact: Dict[str, Any], text: str, known_facts: List[Dict[str, Any]]) -> None:
    """Turns the model's remarks about a fact into a predicate and the id of the fact it replaces."""
    ends = {str(fact.get("subject") or "").casefold(), str(fact.get("obj") or "").casefold()}
    if fact.pop("same_entity", False) and "user" not in ends:  # "my name is ..." is a fact about the user
        fact.update(predicate=ALSO_KNOWN_AS, description=None)

    def plain(value: Any) -> str:
        return " ".join(str(value or "").casefold().split())

    number, because = fact.pop("replaces", None), plain(fact.pop("replaces_because", None))
    if not number or not 1 <= number <= len(known_facts):
        return
    if not because or because not in plain(text):
        logger.info("Keeping an older fact: the message does not say that it changed")
        return
    old = known_facts[number - 1]
    fact.update(supersedes_fact_id=old["id"], old_obj=old.get("object", old.get("obj")), old_scope=old.get("scope"))


def extract_facts_from_messages(
    messages: List[Any],
    llm: Optional[Any] = None,
    agent_id: str = "agent-1",
    user_scope: str = "AUTO",
    target_text: Optional[str] = None,
    recent_history: Optional[List[str]] = None,
    known_facts: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Extracts structured FactItem objects from user factual statements."""
    from langchain_core.messages import HumanMessage, SystemMessage

    latest_user_msg = ""
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            latest_user_msg = m.content
            break
        elif isinstance(m, dict) and m.get("role") == "user":
            latest_user_msg = m.get("content", "")
            break

    user_text = target_text.strip() if (target_text and target_text.strip()) else latest_user_msg.strip()
    if not user_text:
        return []

    lower_text = user_text.lower()

    # Never extract facts from pure questions or inquiries
    question_starters = (
        "what", "who", "where", "when", "why", "how",
        "does", "do", "did", "is there", "can you", "tell me", "explain"
    )
    if user_text.endswith("?") or any(lower_text.startswith(q) for q in question_starters):
        return []

    if llm is not None and hasattr(llm, "with_structured_output"):
        try:
            structured_llm = llm.with_structured_output(FactExtractionPatch)
            sys_msg = SystemMessage(
                content=(
                    "Extract durable factual statements, configurations, relationships, parameters, and properties from the text into standard (Subject, Predicate, Object) triples.\n"
                    "RULES:\n"
                    "- Subject: The primary entity, actor, or component explicitly mentioned in the text (e.g. 'EntityA', 'ServiceAlpha', 'PersonX').\n"
                    "- Predicate: A concise, canonical relation name in UPPERCASE SNAKE_CASE describing the relationship (e.g. 'DEPENDS_ON', 'MAINTAINS', 'AUTHENTICATES_VIA', 'APPROVED', 'RUNS', 'REPORTS_TO').\n"
                    "- Object: The specific target entity, property, attribute, or value directly mentioned in the text (e.g. 'EntityB', 'ComponentY', 'Version1.0'). Never use placeholders like 'value', 'Object', or 'none'.\n"
                    "- Quote: An exact verbatim substring of the user's message providing direct evidence for the triple.\n"
                    "- Compound Clauses: Decompose compound sentences and relative clauses (e.g., 'A depends on B, which connects to C') into separate triples so no clause is dropped.\n"
                    "- Names: Replace pronouns and descriptions such as 'the service' with the name they stand for in the conversation. Otherwise write every name exactly as the text does, even if a longer or different one is known: who or what a name means is decided later.\n"
                    "- Speaker: The person who wrote the text ('I', 'me', 'my') is always called 'User', even if their name is known. If they say their name, that is one more fact: User HAS_NAME 'PersonX'. 'We' and 'our team' stand for a group: write its name if the conversation makes clear which one it is, otherwise describe it from outside ('User's team', 'User's family').\n"
                    "- Two Names: If the text says that two names mean the same person or thing ('PersonX is PersonY's nickname', 'ABC stands for NameZ', 'by X I mean Y'), return one fact with both names and same_entity true. Roles, types and properties ('PersonX is the CTO') are not names.\n"
                    "- Changes: The known facts are given for one purpose: to find those that the text makes untrue. Set replaces only if the text itself says that something changed, stopped or was wrong ('switched from A to B', 'no longer', 'instead', 'actually it is'), and then also use the predicate of the known fact. Someone can use, own, like or know many things at once, so another one of them replaces nothing. Extract nothing from the known facts.\n"
                    "- Software State Changes: When a system, service or other software was upgraded, migrated or switched, use RUNS or USES. Never use these for a person's whereabouts.\n"
                    "- Moves: When a person moved or relocated to a place, use LIVES_IN ('PersonX moved to CityY' -> PersonX LIVES_IN CityY). A person moving to a team, role or employer is not a change of home: use MEMBER_OF, HAS_ROLE or WORKS_FOR.\n"
                    "- Temporary States: Facts that hold for a limited time (absences, travel, duty rosters, temporary roles) are facts too; never skip them. Name the state in the predicate and put the period in the object as absolute dates, worked out from the calendar below ('PersonX is on call tomorrow' -> PersonX ON_CALL 'YYYY-MM-DD'; for longer periods 'YYYY-MM-DD to YYYY-MM-DD').\n"
                    "- Completeness: Every factual sentence must yield at least one triple.\n"
                    "- Strictly ground all triples in the text and context: NEVER invent, hallucinate, or copy entities, projects, or values not explicitly present in the text or context.\n"
                    "- Preferences: What someone likes, dislikes or prefers is a fact about them (PersonX DISLIKES 'ThingY').\n"
                    "- Do NOT extract questions, other opinions, or hypotheticals.\n"
                    f"CALENDAR: {describe_calendar(local_now())}"
                )
            )
            known = [f for f in known_facts or [] if f.get("id") and f.get("status", "active") == "active"]
            known_lines = [f"{f.get('subject')} {f.get('predicate')} {f.get('object', f.get('obj'))}" for f in known]
            if recent_history:
                history_lines = "\n".join(f"- {h.strip()}" for h in recent_history if h and h.strip())
                human_text = (
                    f"Prior conversation context (only for working out what words refer to; extract nothing from it):\n{history_lines}\n\n"
                    f"Current statement to extract facts from:\n{user_text}"
                )
            else:
                human_text = user_text
            if known:
                numbered = "\n".join(f"{i}. {line}" for i, line in enumerate(known_lines, start=1))
                human_text = f"Known facts:\n{numbered}\n\n{'' if recent_history else 'Current statement to extract facts from:' + chr(10)}{human_text}"

            res = structured_llm.invoke([sys_msg, HumanMessage(content=human_text)])
            facts = res.facts if isinstance(res, FactExtractionPatch) else (res.get("facts", []) if isinstance(res, dict) else [])
            extracted = []
            for r in facts:
                dumped = r.model_dump() if hasattr(r, "model_dump") else (r if isinstance(r, dict) else {})
                if spoken_by_user(str(dumped.get("subject") or ""), user_text):
                    dumped.update(subject="User", description=None)
                context_lines = [*(recent_history or []), *known_lines]
                if context_lines and copied_from_context(
                    str(dumped.get("subject") or ""), str(dumped.get("obj") or ""), user_text, context_lines
                ):
                    logger.info("Ignoring a fact taken from earlier conversation, not from this statement")
                    continue
                if dumped.get("subject"):
                    s = str(dumped["subject"]).strip()
                    if s.lower().startswith("the "):
                        dumped["subject"] = s[4:].strip()
                    elif s.lower().startswith("a "):
                        dumped["subject"] = s[2:].strip()
                    elif s.lower().startswith("an "):
                        dumped["subject"] = s[3:].strip()
                if dumped.get("predicate"):
                    dumped["predicate"] = predicate_registry.normalize(dumped["predicate"])
                _read_relations(dumped, user_text, known)
                dumped["quote"] = _full_quote(dumped["quote"], user_text) if dumped.get("quote") else user_text
                if not dumped.get("scope") or dumped.get("scope") in ("AUTO", "GLOBAL"):
                    dumped["scope"] = resolve_scope_for_content(str(dumped), agent_id=agent_id, default_scope=user_scope)
                extracted.append(dumped)
            if extracted:
                return extracted
        except Exception as exc:
            logger.warning("Structured LLM extraction failed, falling back: %s", exc)

    rel_patterns = [
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:routes(?: traffic)? to)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "ROUTES_TO", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:connects to|connects with)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "CONNECTS_TO", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:depends on|relies on)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "DEPENDS_ON", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:authenticates via|authenticates with)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "AUTHENTICATES_VIA", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:reports to)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "REPORTS_TO", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+is (?:the )?lead architect of\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(2).strip(), "LEAD_ARCHITECT", m.group(1).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:now )?leads\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(2).strip(), "LEAD_ARCHITECT", m.group(1).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+uses?\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "USES", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:runs on|is running|runs)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "RUNS", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:complies with|certified for)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "COMPLIES_WITH", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:enforces|has)\s+(?:an?\s+)?(?:latency\s+)?SLA\s+(?:of\s+|under\s+)?([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*|\.|$).*|$)", lambda m: (m.group(1).strip(), "HAS_SLA", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:was infected with|infected with)\s+([A-Za-z0-9_.\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip(), "INFECTED_WITH", m.group(2).strip(), m.group(0).strip())),
        (r"^(?:my\s+)?favorite color is\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: ("User", "FAVORITE_COLOR", m.group(1).strip(), m.group(0).strip())),
        (r"^(?:i am\s+)?(?:looking for|interested in)\s+(?:a|an)?\s*([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: ("User", "PREFERS", m.group(1).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_\s]+?)\s+(?:lives in|resides in|based in)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "LIVES_IN", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_\s]+?)\s+(?:likes|loves|prefers|enjoys)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "LIKES", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_\s]+?)\s+(?:works for|works at|employed by)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "WORKS_FOR", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_\s]+?)\s+is (?:an?)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "IS_A", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_\s]+?)\s+is\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "IS", m.group(2).strip(), m.group(0).strip())),
        (r"^(?:the\s+)?(?:production\s+)?cutover\s+date\s+is\s+([A-Za-z0-9\s,]+?)(?:(?:\s+and\s+|\s*,\s*|\.|\s*make\b).*|$)", lambda m: (agent_id, "PRODUCTION_CUTOVER_DATE", m.group(1).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+(?:exhibits|manifests|demonstrates)\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip(), "EXHIBITS", m.group(2).strip(), m.group(0).strip())),
        (r"^([A-Za-z0-9_.\s]+?)\s+has\s+([A-Za-z0-9_\s]+?)(?:(?:\s+and\s+|\s*,\s*).*|$)", lambda m: (m.group(1).strip().title(), "HAS", m.group(2).strip(), m.group(0).strip())),
    ]

    clean_text = re.sub(r"^(?:store\s+fact:|fact:|add\s+fact:|remember\s+that|remember:|note\s+that)\s*", "", user_text, flags=re.IGNORECASE).strip()

    clauses = [
        c.strip() for c in re.split(r"(?<=[.!?;\n])\s+|,\s+which\s+|,\s+and\s+", clean_text)
        if c.strip() and len(c.strip()) > 3
    ]
    if not clauses:
        clauses = [clean_text]

    extracted_list = []
    seen_keys = set()
    for clause in clauses:
        registered = _match_registered_predicate(clause)
        patterns = list(rel_patterns)
        if registered:
            patterns.append((r".*", lambda m, t=registered, c=clause: (*t, c)))
        for pat, extractor in patterns:
            m = re.match(pat, clause, re.IGNORECASE)
            if m:
                subj, pred, obj, quote_match = extractor(m)
                if subj.lower() in ("my", "i", "me"):
                    subj = "User"
                k = (subj.lower(), pred, obj.lower())
                if k not in seen_keys:
                    seen_keys.add(k)
                    quote = quote_match if quote_match in user_text else (clause if clause in user_text else user_text)
                    resolved_scope = resolve_scope_for_content(clause, agent_id=agent_id, default_scope=user_scope)
                    fact = FactItem(
                        subject=subj,
                        predicate=pred,
                        obj=obj,
                        scope=resolved_scope,
                        description=f"{subj} {pred} {obj}",
                        quote=quote,
                        confidence=1.0,
                    )
                    extracted_list.append(fact.model_dump())
                break
    if extracted_list:
        return extracted_list

    if lower_text.startswith(("store fact:", "fact:", "add fact:", "remember that", "remember:", "note that")):
        raw_fact = clean_text or user_text
        parts = [p.strip() for p in raw_fact.split(",") if p.strip()]
        if len(parts) == 3:
            subj, pred, obj = parts[0], parts[1], parts[2]
        elif " is the " in raw_fact.lower():
            idx = raw_fact.lower().find(" is the ")
            subj = raw_fact[:idx].strip()
            pred = "IS_THE"
            obj = raw_fact[idx + 8:].strip()
        elif " is " in raw_fact.lower():
            idx = raw_fact.lower().find(" is ")
            subj = raw_fact[:idx].strip()
            pred = "IS"
            obj = raw_fact[idx + 4:].strip()
        else:
            subj, pred, obj = agent_id, "STORED_FACT", raw_fact

        resolved_scope = resolve_scope_for_content(raw_fact, agent_id=agent_id, default_scope=user_scope)
        fact = FactItem(
            subject=subj,
            predicate=pred,
            obj=obj,
            scope=resolved_scope,
            description=raw_fact,
            quote=user_text,
            confidence=1.0,
        )
        return [fact.model_dump()]

    resolved_scope = resolve_scope_for_content(user_text, agent_id=agent_id, default_scope=user_scope)
    # Not parseable as a triple: keep the user's own words as a note
    fact = FactItem(
        subject=agent_id,
        predicate="STORED_FACT",
        obj=clean_text or user_text,
        scope=resolved_scope,
        description=clean_text or user_text,
        quote=user_text,
        confidence=1.0,
    )
    return [fact.model_dump()]


def extract_state_deltas(
    target_text: str,
    active_entity_state: Optional[List[Dict[str, Any]]] = None,
    temporal_anchor: Optional[datetime] = None,
    llm: Optional[Any] = None,
    agent_id: str = "agent-1",
    user_scope: str = "AUTO",
    recent_history: Optional[List[str]] = None,
) -> List[ProposedMutation]:
    """Extracts structured state mutations conditioned on prior active entity state.

    Handles dense entity seeding, conflict resolution, relative date math,
    and distinguishes planned future states from executed migrations.
    """
    clean_text = target_text.strip()
    if not clean_text:
        return []

    active_facts = active_entity_state or []

    # Map of existing predicates -> active facts for prior knowledge
    existing_by_pred: Dict[str, List[Dict[str, Any]]] = {}
    for f in active_facts:
        if isinstance(f, dict):
            p = predicate_registry.normalize(f.get("predicate", ""))
            existing_by_pred.setdefault(p, []).append(f)

    # 2. General Planned vs Completed Distinctions
    plan_match = re.search(r"we plan to migrate (?:to )?([A-Za-z0-9_\s]+?)(?: in [A-Za-z0-9_\s]+|\.|$)", clean_text, re.IGNORECASE)
    if plan_match:
        target_tech = plan_match.group(1).strip()
        subj = agent_id
        return [ProposedMutation(
            action=DeltaAction.PLAN,
            subject=subj,
            predicate="PLANNED_TARGET",
            obj=target_tech,
            scope=user_scope if user_scope != "AUTO" else "GLOBAL",
            description=f"Planned migration target: {target_tech}",
            quote=plan_match.group(0).strip(),
            confidence=1.0,
        )]

    # 3. Retractions / Explicit Revocation Directives
    retract_match = re.search(r"(?:forget|retract|delete|revoke)\s+(?:that\s+)?(.+?)(?:[.!?](?=\s|$)|$)", clean_text, re.IGNORECASE)
    if retract_match:
        target_info = retract_match.group(1).strip()
        return [ProposedMutation(
            action=DeltaAction.RETRACT,
            subject=agent_id,
            predicate="REVOKE_FACT",
            obj=target_info,
            scope=user_scope if user_scope != "AUTO" else "GLOBAL",
            description=f"Retract memory about: {target_info}",
            quote=retract_match.group(0).strip(),
            confidence=1.0,
        )]

    # 4. Standard relational patterns fallback
    raw_facts = extract_facts_from_messages(
        [],
        llm=llm,
        agent_id=agent_id,
        user_scope=user_scope,
        target_text=clean_text,
        recent_history=recent_history,
        known_facts=active_facts,
    )
    mutations = []
    for rf in raw_facts:
        if _is_change_of_home(rf, existing_by_pred.get("LIVES_IN", [])):
            rf = {**rf, "predicate": "LIVES_IN", "description": None}
        mutations.append(ProposedMutation(
            action=DeltaAction.SUPERSEDE if rf.get("supersedes_fact_id") else DeltaAction.ADD,
            subject=rf.get("subject", agent_id),
            predicate=rf.get("predicate", "FACT"),
            obj=rf.get("obj", "value"),
            scope=rf.get("scope", user_scope),
            description=rf.get("description"),
            quote=rf.get("quote"),
            confidence=rf.get("confidence", 1.0),
            old_obj=rf.get("old_obj"),
            supersedes_fact_id=rf.get("supersedes_fact_id"),
            sensitivity=rf.get("sensitivity") or Sensitivity.NONE,
            metadata={"old_scope": rf["old_scope"]} if rf.get("old_scope") else {},
        ))
    return mutations
