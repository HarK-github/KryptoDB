"""Turn Understanding and Message Decomposition via Structured LLM Output.

Implements TurnAnalyzer port to decompose mixed messages, resolve coreferences,
distinguish durable facts from opinions/questions/hypotheticals, and generate
self-contained retrieval queries.
"""

from __future__ import annotations

import json
import logging
import re
from enum import Enum
from typing import Any, Dict, List, Optional, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from kryptodb.core.memory.conversation import names_the_speaker, is_pronoun, recent_turns, replace_pronouns
from kryptodb.core.message_text import message_text
from kryptodb.core.settings import settings

logger = logging.getLogger("kryptodb.core.memory.turn_analysis")


class SegmentType(str, Enum):
    STATEMENT = "STATEMENT"
    PREFERENCE = "PREFERENCE"
    QUESTION = "QUESTION"
    COMMAND = "COMMAND"
    OPINION = "OPINION"
    CHITCHAT = "CHITCHAT"
    HYPOTHETICAL = "HYPOTHETICAL"
    CORRECTION = "CORRECTION"
    TEMPORAL_MODIFICATION = "TEMPORAL_MODIFICATION"
    RETRACTION = "RETRACTION"
    PLANNED_ACTION = "PLANNED_ACTION"


class EntityResolution(str, Enum):
    COREFERENCE = "coreference"
    EXPLICIT = "explicit"
    UNRESOLVED = "unresolved"


class AnalyzedSegment(BaseModel):
    """Decomposed contiguous text span from the user's turn."""

    text: str = Field(description="Exact verbatim span of the user message")
    type: SegmentType = Field(description="Segment category")
    durable: bool = Field(
        default=True,
        description="True if segment conveys durable facts/preferences/specifications intended for long-term memory.",
    )
    temporary: bool = Field(
        default=False,
        description="True if segment states transient, situational, or ephemeral context.",
    )


class MentionedEntity(BaseModel):
    """Entity reference identified and resolved from discourse."""

    surface: str = Field(description="Surface word, phrase, or pronoun used in user message")
    resolved_to: Optional[str] = Field(
        default=None,
        description="Resolved canonical entity name, or None if unresolved",
    )
    kind: str = Field(default="PERSON", description="Entity category: PERSON, ORG, CONCEPT, etc.")
    resolution: EntityResolution = Field(
        default=EntityResolution.EXPLICIT,
        description="Method used to resolve entity: explicit, coreference, or unresolved",
    )


class TurnAnalysisResult(BaseModel):
    """Structured understanding of a conversational turn."""

    segments: List[AnalyzedSegment] = Field(
        default_factory=list,
        description="Discourse segments split from user message",
    )
    mentioned_entities: List[MentionedEntity] = Field(
        default_factory=list,
        description="Entities mentioned and their resolutions",
    )
    retrieval_needed: bool = Field(
        default=False,
        description="True if memory lookup is necessary to answer or assist the user",
    )
    retrieval_query: Optional[str] = Field(
        default=None,
        description="Rewritten, self-contained search query with pronouns and references resolved",
    )


@runtime_checkable
class TurnAnalyzer(Protocol):
    """Protocol for turn analysis and discourse decomposition."""

    def analyze_turn(
        self,
        latest_message: str,
        conversation_history: Optional[List[Any]] = None,
        focus_entity: Optional[str] = None,
    ) -> TurnAnalysisResult:
        """Decomposes a user turn into validated structured segments and retrieval instructions."""
        ...


ANALYZER_SYSTEM_PROMPT = """You are an expert conversational discourse analyzer for a long-term GraphRAG memory system.
Your job is to read the latest user message in the context of recent turns and analyze it into a strict JSON schema.

RULES:
1. SPLIT MIXED MESSAGES:
   A single message may contain statements, opinions, corrections, temporal updates, and commands. You must split them into distinct, non-overlapping segments.
   - STATEMENT: Factual disclosures about the world, systems, or people ("Alice lives in Berlin", "Apollo Service uses Redis 7").
   - PREFERENCE: Expressed likes, dislikes, favorite items, dietary rules ("I like espresso", "He enjoys reading").
   - OPINION: Subjective assessments or value judgments ("he is very interesting person", "that movie is great").
   - QUESTION: Requests for information, inquiries, queries, or requests to synthesize/summarize/compare stored knowledge ("what does he like to read?", "where is my key?", "generate a summary of Apollo Service", "compare the trade-offs between Raft and Paxos").
   - COMMAND: Operational directives to the system ("confirm you've logged these details", "stop", "pause").
   - CHITCHAT: Greetings, pleasantries, small talk, gratitude ("hello", "thanks", "bye"). Also passing remarks about how things are at this moment, such as the weather, a mood or what someone is just doing, if nobody would need to know them tomorrow ("I am standing outside right now", "what a grey day"). Not CHITCHAT but STATEMENT: absences, illness, travel, appointments, deadlines, outages, and anything that holds in general or happens regularly.
   - HYPOTHETICAL: Speculative or hedged statements ("I might try vegan food tomorrow", "maybe we should go").
   - CORRECTION: Updates, overrides, or corrections to existing facts ("migrate the cache to Memcached instead", "actually, she is the lead").
   - TEMPORAL_MODIFICATION: Date or timeline adjustments ("push the launch back by 10 days", "reschedule to Dec 1").
   - RETRACTION: Directives to delete, revoke, or forget prior memory ("forget my old address", "do not remember that").
   - PLANNED_ACTION: Planned future migrations, roadmaps, or scheduled tasks ("we plan to migrate to ScyllaDB next quarter").

2. DURABILITY POLICY:
   - Factual disclosures, project parameters, technical configurations, specifications, architecture decisions, team roles, requirements, user preferences, corrections, temporal modifications, and planned actions MUST have durable=true.
   - ONLY mark durable=false if the segment is:
     * A QUESTION or inquiry seeking stored information (durable=false).
     * Pure CHITCHAT, pleasantries, or greetings (durable=false).
     * Pure COMMAND or operational directive (e.g. "Confirm you've logged these details", "Summarize the project") (durable=false).
     * RETRACTION (durable=false, but flags memory removal/revocation).
     * HYPOTHETICAL or speculative statements (e.g. "I might try vegan food tomorrow") (durable=false).
     * Pure transient/situational context (e.g. "I am standing outside right now") (durable=false).
   - Every factual STATEMENT, CORRECTION, TEMPORAL_MODIFICATION, and PLANNED_ACTION describing projects, systems, people, relationships, or world facts MUST be durable=true.
   - OPINION must have durable=false unless expressing a stable personal preference.

3. PRONOUN & COREFERENCE RESOLUTION:
   - Inspect recent turns and the focus entity to resolve pronouns ("he", "she", "they", "it").
   - If "he" refers to a person mentioned in recent turns (e.g. "Bob Smith"), resolve it:
     surface="he", resolved_to="Bob Smith", resolution="coreference".
   - Resolve each pronoun on its own. If only one named person in the recent turns can fit it, that is the antecedent, even if
     another pronoun was left unclear earlier ("They approved it." [unclear] "Marek joined the team." "He starts on Monday." -> "He" is Marek).
   - If a pronoun has no clear antecedent in context, or several named people fit equally well, mark it:
     surface="he", resolved_to=null, resolution="unresolved".
   - NEVER invent or guess an antecedent if none was mentioned.

4. RETRIEVAL PLANNING:
   - retrieval_needed is FALSE for pure statements with no questions, pure greetings, gratitude, or purely operational commands.
   - retrieval_needed is TRUE whenever there is a QUESTION or request seeking stored information or synthesis of prior context (e.g. summaries, reports, sign-offs, comparisons).
   - retrieval_query MUST be a rewritten, self-contained search query with all pronouns replaced by the canonical entity name (e.g. "what does Bob Smith like to read", "Apollo Service parameters").
   - If retrieval_needed is false, retrieval_query should be null.

5. VERBATIM QUOTES:
   - Each segment's `text` MUST be an exact span from the user message. Do not alter the user's words in segment.text.
   - Tolerate typos in entities (e.g. "softwre engneer" -> normalized meaning in the query).

Return STRICT JSON matching the TurnAnalysisResult schema.
"""


class PronounCandidates(BaseModel):
    pronoun: str = Field(description="The pronoun, as written in the message")
    candidates: List[str] = Field(
        default_factory=list,
        description="Every name in the conversation that the pronoun could stand for; empty if none fits",
    )


class PronounCandidatesResult(BaseModel):
    pronouns: List[PronounCandidates] = Field(default_factory=list)


PRONOUN_PROMPT = """For each listed pronoun in the latest message, list every person or thing named in the conversation that it could stand for.
Copy the names as written there. Leave out names that do not fit the pronoun's gender or number, or the sentence.
List all that fit, even if one seems more likely. Earlier pronouns that nobody explained do not matter and are not names."""


class LLMTurnAnalyzer:
    """Production TurnAnalyzer powered by an LLM with structured output."""

    def __init__(self, llm: Optional[Any] = None):
        self.llm = llm
        self._structured_llm = None
        if self.llm and hasattr(self.llm, "with_structured_output"):
            try:
                self._structured_llm = self.llm.with_structured_output(TurnAnalysisResult)
            except Exception as exc:
                logger.debug("Could not bind with_structured_output: %s", exc)

    def analyze_turn(
        self,
        latest_message: str,
        conversation_history: Optional[List[Any]] = None,
        focus_entity: Optional[str] = None,
    ) -> TurnAnalysisResult:
        clean_text = latest_message.strip()
        if not clean_text:
            return TurnAnalysisResult(
                segments=[
                    AnalyzedSegment(
                        text="",
                        type=SegmentType.CHITCHAT,
                        durable=False,
                        temporary=False,
                    )
                ],
                mentioned_entities=[],
                retrieval_needed=False,
                retrieval_query=None,
            )

        # Format context turns
        history_text = "\n".join(recent_turns(conversation_history or [], current=clean_text).lines())

        user_prompt = (
            f"Context (recent turns):\n{history_text if history_text else 'None'}\n\n"
            f"Current Focus Entity: {focus_entity or 'None'}\n\n"
            f"Latest User Message:\n\"{clean_text}\"\n\n"
            f"Analyze the message into segments, entities, and retrieval planning as specified."
        )

        if self._structured_llm is not None:
            try:
                from langchain_core.messages import HumanMessage, SystemMessage

                res = self._structured_llm.invoke(
                    [
                        SystemMessage(content=ANALYZER_SYSTEM_PROMPT),
                        HumanMessage(content=user_prompt),
                    ]
                )
                if isinstance(res, dict):
                    res = TurnAnalysisResult.model_validate(res)
                if isinstance(res, TurnAnalysisResult):
                    self._recheck_unclear_pronouns(res, clean_text, history_text)
                    return self._enforce_safety_rules(res, clean_text)
                if hasattr(res, "intent"):
                    intent_val = getattr(res.intent, "value", str(res.intent)).lower()
                    segs = []
                    info = getattr(res, "info_text", None)
                    inq = getattr(res, "inquiry_text", None)
                    if info:
                        segs.append(AnalyzedSegment(text=info, type=SegmentType.STATEMENT, durable=True))
                    if inq:
                        segs.append(AnalyzedSegment(text=inq, type=SegmentType.QUESTION, durable=False))
                    if not segs:
                        if intent_val == "chitchat":
                            stype = SegmentType.CHITCHAT
                            dur = False
                        elif intent_val == "inquiry":
                            stype = SegmentType.QUESTION
                            dur = False
                        elif intent_val == "statement":
                            stype = SegmentType.STATEMENT
                            dur = True
                        else:
                            stype = SegmentType.STATEMENT
                            dur = getattr(res, "should_store_memory", True)
                        segs.append(AnalyzedSegment(text=clean_text, type=stype, durable=dur))

                    return TurnAnalysisResult(
                        segments=segs,
                        mentioned_entities=[],
                        retrieval_needed=getattr(res, "should_search_memory", False),
                        retrieval_query=getattr(res, "search_keywords", None) or (inq or clean_text),
                    )
            except Exception as exc:
                logger.warning("Structured LLM turn analysis failed, falling back: %s", exc)

        # Fallback to standard invoke + JSON parse
        if self.llm is not None:
            try:
                from langchain_core.messages import HumanMessage, SystemMessage

                json_prompt = (
                    ANALYZER_SYSTEM_PROMPT
                    + "\nRespond with a single valid JSON object with keys: segments, mentioned_entities, retrieval_needed, retrieval_query."
                )
                resp = self.llm.invoke(
                    [
                        SystemMessage(content=json_prompt),
                        HumanMessage(content=user_prompt),
                    ]
                )
                raw_content = message_text(resp)
                clean_raw = re.sub(r"^```(?:json)?\s*", "", raw_content.strip(), flags=re.MULTILINE)
                clean_raw = re.sub(r"\s*```$", "", clean_raw.strip(), flags=re.MULTILINE)
                idx = clean_raw.find("{")
                if idx != -1:
                    parsed, _ = json.JSONDecoder().raw_decode(clean_raw[idx:])
                    res = TurnAnalysisResult.model_validate(parsed)
                    return self._enforce_safety_rules(res, clean_text)
            except Exception as exc:
                logger.warning("Prompt-based LLM turn analysis failed: %s", exc)

        # Deterministic rule-based fallback when LLM is unavailable
        return self._heuristic_analyze_turn(clean_text, conversation_history, focus_entity)

    def _recheck_unclear_pronouns(self, result: TurnAnalysisResult, message: str, history: str) -> None:
        """Asks about unclear pronouns separately, and resolves those that only one name fits.

        Smaller models tend to call a pronoun unclear because an earlier one was. Listing who it
        could be is an easier task, and the decision is made here: none or several stay unclear.
        """
        unclear = [
            e for e in result.mentioned_entities
            if is_pronoun(e.surface) and (e.resolution == EntityResolution.UNRESOLVED or not e.resolved_to)
        ]
        if not unclear or not history:
            return
        try:
            from langchain_core.messages import HumanMessage, SystemMessage

            listed = ", ".join(sorted({e.surface.strip().lower() for e in unclear}))
            answer = self.llm.with_structured_output(PronounCandidatesResult).invoke([
                SystemMessage(content=PRONOUN_PROMPT),
                HumanMessage(content=f"Conversation:\n{history}\n\nLatest message: {message}\n\nPronouns: {listed}"),
            ])
            if not isinstance(answer, PronounCandidatesResult):
                return
        except Exception as exc:
            logger.warning("Could not recheck unclear pronouns, they stay unclear: %s", exc)
            return

        found: Dict[str, set] = {}
        for item in answer.pronouns:
            found.setdefault(item.pronoun.strip().lower(), set()).update(c.strip() for c in item.candidates)
        for entity in unclear:
            names = found.get(entity.surface.strip().lower(), set())
            name = next(iter(names)) if len(names) == 1 else ""
            if name and not is_pronoun(name) and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", history, re.IGNORECASE):
                entity.resolved_to, entity.resolution = name, EntityResolution.COREFERENCE
                if result.retrieval_query:
                    result.retrieval_query = replace_pronouns(result.retrieval_query, {entity.surface.strip(): name})

    def _enforce_safety_rules(self, result: TurnAnalysisResult, original_text: str) -> TurnAnalysisResult:
        """Code-level safety enforcement guarding against LLM policy leakage."""
        for entity in result.mentioned_entities:
            # "I" and "my flight" are never unclear: they belong to the person who is speaking
            if entity.resolution == EntityResolution.UNRESOLVED and names_the_speaker(entity.surface):
                entity.resolution = EntityResolution.EXPLICIT
                entity.resolved_to = entity.resolved_to or entity.surface
        cleaned_segments = []
        for seg in result.segments:
            # Questions, commands, chitchat, hypotheticals, retractions can NEVER be durable
            if seg.type in (
                SegmentType.QUESTION,
                SegmentType.COMMAND,
                SegmentType.CHITCHAT,
                SegmentType.HYPOTHETICAL,
                SegmentType.RETRACTION,
            ):
                seg.durable = False
            elif seg.type == SegmentType.OPINION and not settings.allow_subjective_predicates:
                seg.durable = False
            elif seg.type in (
                SegmentType.STATEMENT,
                SegmentType.PREFERENCE,
                SegmentType.CORRECTION,
                SegmentType.TEMPORAL_MODIFICATION,
                SegmentType.PLANNED_ACTION,
            ):
                has_unresolved_coref = any(
                    e.resolution == EntityResolution.UNRESOLVED
                    and re.search(rf"\b{re.escape(e.surface)}\b", seg.text, re.IGNORECASE)
                    for e in result.mentioned_entities
                )
                if not seg.temporary and not has_unresolved_coref:
                    seg.durable = True
                elif has_unresolved_coref:
                    seg.durable = False
            cleaned_segments.append(seg)
        lowered = original_text.lower()
        is_synthesis = bool(re.search(r"\b(summary|sign-off|report|compare)\b", lowered))
        if is_synthesis:
            result.retrieval_needed = True
            if not result.retrieval_query:
                result.retrieval_query = original_text.strip()
            for seg in result.segments:
                if re.search(r"\b(generate|summarize|sign-off|compare)\b", seg.text, re.IGNORECASE):
                    seg.type = SegmentType.QUESTION
                    seg.durable = False

        # If retrieval is not needed, clear retrieval_query
        if not result.retrieval_needed:
            result.retrieval_query = None

        return result

    def _heuristic_analyze_turn(
        self,
        clean_text: str,
        conversation_history: Optional[List[Any]] = None,
        focus_entity: Optional[str] = None,
    ) -> TurnAnalysisResult:
        lowered = clean_text.lower()
        if lowered in ("hi", "hello", "hey", "howdy", "greetings", "thanks", "thank you", "bye") or lowered.startswith("good morning"):
            return TurnAnalysisResult(
                segments=[AnalyzedSegment(text=clean_text, type=SegmentType.CHITCHAT, durable=False)],
                mentioned_entities=[],
                retrieval_needed=False,
                retrieval_query=None,
            )

        question_starters = ("what", "where", "who", "when", "why", "how", "tell me", "explain", "does", "do", "can", "compare", "generate", "summarize")
        command_starters = ("confirm", "please confirm", "forget", "clear", "stop", "delete", "make sure", "keep")
        raw_sentences = [s.strip() for s in re.split(r'(?<=[.?!])\s+', clean_text) if s.strip()]

        if len(raw_sentences) > 1:
            segs = []
            ret_query = None
            for sent in raw_sentences:
                s_low = sent.lower()
                is_q = sent.endswith("?") or any(s_low.startswith(q) for q in question_starters)
                is_retract = any(w in s_low for w in ("forget", "delete", "retract"))
                is_cmd = any(s_low.startswith(c) for c in command_starters)

                if is_q:
                    segs.append(AnalyzedSegment(text=sent, type=SegmentType.QUESTION, durable=False))
                    if not ret_query:
                        ret_query = sent.rstrip("?").strip()
                elif is_retract:
                    segs.append(AnalyzedSegment(text=sent, type=SegmentType.RETRACTION, durable=False))
                elif is_cmd:
                    segs.append(AnalyzedSegment(text=sent, type=SegmentType.COMMAND, durable=False))
                else:
                    segs.append(AnalyzedSegment(text=sent, type=SegmentType.STATEMENT, durable=True))

            has_q = any(s.type == SegmentType.QUESTION for s in segs)
            return TurnAnalysisResult(
                segments=segs,
                mentioned_entities=[],
                retrieval_needed=has_q,
                retrieval_query=ret_query if has_q else None,
            )

        if any(lowered.startswith(w) for w in ("forget", "delete", "retract", "remove", "clear")):
            return TurnAnalysisResult(
                segments=[AnalyzedSegment(text=clean_text, type=SegmentType.RETRACTION, durable=False)],
                mentioned_entities=[],
                retrieval_needed=False,
                retrieval_query=None,
            )

        if any(lowered.startswith(w) for w in ("confirm", "please confirm", "stop")):
            return TurnAnalysisResult(
                segments=[AnalyzedSegment(text=clean_text, type=SegmentType.COMMAND, durable=False)],
                mentioned_entities=[],
                retrieval_needed=False,
                retrieval_query=None,
            )

        is_question = clean_text.endswith("?") or any(lowered.startswith(q) for q in question_starters)
        if is_question:
            return TurnAnalysisResult(
                segments=[AnalyzedSegment(text=clean_text, type=SegmentType.QUESTION, durable=False)],
                mentioned_entities=[],
                retrieval_needed=True,
                retrieval_query=clean_text.rstrip("?").strip(),
            )

        return TurnAnalysisResult(
            segments=[AnalyzedSegment(text=clean_text, type=SegmentType.STATEMENT, durable=True)],
            mentioned_entities=[],
            retrieval_needed=lowered.startswith("store fact:"),
            retrieval_query=clean_text if lowered.startswith("store fact:") else None,
        )


def __getattr__(name: str):
    if name == "FakeTurnAnalyzer":
        from tests.fakes import FakeTurnAnalyzer
        return FakeTurnAnalyzer
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")



turn_analyzer = LLMTurnAnalyzer()
