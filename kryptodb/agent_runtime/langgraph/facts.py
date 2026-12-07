"""Conversions between the memory API's payloads and the agent's fact and event dictionaries."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from kryptodb.core.retrieval.query import STOP_WORDS

PLACEHOLDER_PREDICATES = frozenset({"QUERY", "PROCESSED_QUERY", "PROCESSED_MESSAGE"})

# Words that carry no identifying information in a request such as "forget what Alice uses".
_FILLER_WORDS = frozenset(
    "a about all an and any anything does fact facts forget i is me memory my of please "
    "retract delete remove revoke s that the thing what where which who".split()
)


def facts_from_search_hits(hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Flattens /v1/memory/search results into one fact per graph edge.

    A hit is a path of one or more edges. Each edge is a separately stored (and separately
    revocable) fact, so paths are expanded and edges shared between paths appear once.
    """
    facts: Dict[str, Dict[str, Any]] = {}
    for hit in hits:
        for step in hit["provenance_path"]:
            edge_id = step["edge_id"]
            if edge_id in facts:
                continue
            triple = f"{step['source']} {step['predicate']} {step['target']}"
            status = step.get("status", "active")
            facts[edge_id] = {
                "id": edge_id,
                "subject": step["source"],
                "predicate": step["predicate"],
                "object": step["target"],
                "scope": step["scope"],
                "confidence": step["confidence"],
                "status": status,
                "description": step.get("description"),
                "valid_from": step.get("valid_from"),
                "valid_until": step.get("valid_until"),
                "summary": triple if status == "active" else f"[{status}] {triple}",
                "citation": f"scope:{step['scope']}, fact:{edge_id}",
            }
    return list(facts.values())


def stored_facts(facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drops the bookkeeping placeholders recorded when a search returned nothing."""
    return [f for f in facts if isinstance(f, dict) and f.get("predicate") not in PLACEHOLDER_PREDICATES]


def _words(text: Any) -> str:
    """Lowercased words padded with spaces, so ' x ' in _words(t) is a whole-word test."""
    return f" {' '.join(re.findall(r'[^\W_]+', str(text or '').casefold()))} "


def describe_fact(fact: Dict[str, Any]) -> str:
    """Readable form of a fact, marking anything that is no longer current."""
    obj = str(fact.get("object", fact.get("obj", "")))
    if fact.get("predicate") == "STORED_FACT":  # a free-text note; the subject is only its author
        text = obj.rstrip(".")
    else:
        text = f"{fact.get('subject')} {str(fact.get('predicate', '')).replace('_', ' ').lower()} {obj}"
    status = fact.get("status", "active")
    return text if status == "active" else f"{text} ({status})"


def describe_failures(events: List[Dict[str, Any]]) -> str:
    """Tells the user what was not saved or removed; the reply was written before that was known."""
    lines = []
    for event in events:
        if event["status"] in ("ERROR", "SCOPE_REQUIRED") and event["event_type"] == "MEMORY_COMMIT":
            lines.append(f"Not saved: {describe_fact({**event, 'status': 'active'})}.")
        elif event["status"] in ("ERROR", "AMBIGUOUS", "NOT_FOUND") and event["event_type"] == "MEMORY_REVOKE":
            lines.append("Nothing was removed from memory: " + (
                "several facts match." if event["status"] == "AMBIGUOUS" else
                "no stored fact matches." if event["status"] == "NOT_FOUND" else "the request failed."
            ))
    return "\n".join(dict.fromkeys(lines))


def split_by_relevance(question: str, facts: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Splits facts into those matching both an entity and the relation asked about, and the rest."""
    text = _words(question)
    asked = [w for w in text.split() if len(w) > 2 and w not in STOP_WORDS]

    def same_word(a: str, b: str) -> bool:
        # "manage" ~ "manages", "use" ~ "uses": equal apart from an inflected ending
        return min(len(a), len(b)) > 2 and (a.startswith(b) or b.startswith(a)) and abs(len(a) - len(b)) <= 2

    direct, related = [], []
    for fact in facts:
        obj = _words(fact.get("object", fact.get("obj")))
        if fact.get("predicate") == "STORED_FACT":
            matches = bool(asked) and all(any(same_word(a, w) for w in obj.split()) for a in asked)
        else:
            names_entity = _words(fact.get("subject")) in text or obj in text
            relation = _words(fact.get("predicate")).split()
            matches = names_entity and any(same_word(a, w) for a in asked for w in relation)
        (direct if matches else related).append(fact)
    return direct, related


def find_retraction_targets(request: str, facts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Returns the stored facts a "forget ..." request identifies.

    Callers must only revoke when exactly one fact is returned. Naming a subject and predicate
    is enough only if the request says nothing else: "forget what Alice uses" may match
    (Alice, USES, Redis), but "forget that Alice uses Kafka" must not.
    """
    text = _words(request)
    if {"i", "me", "my"} & set(text.split()):
        text += "user "

    both_ends: List[Dict[str, Any]] = []
    exact: List[Dict[str, Any]] = []
    by_predicate: List[Dict[str, Any]] = []
    for fact in stored_facts(facts):
        if not fact.get("id") or fact.get("status", "active") != "active":
            continue
        subject, predicate, obj = (_words(fact.get(k)) for k in ("subject", "predicate", "object"))
        has_subject, has_predicate, has_object = (part.strip() and part in text for part in (subject, predicate, obj))
        if fact.get("predicate") == "STORED_FACT":  # a note has only its text
            has_subject, has_predicate = has_object, False
        if has_subject and has_object:
            both_ends.append(fact)
            if has_predicate:
                exact.append(fact)
        elif has_predicate and (has_subject or has_object):
            named = set((predicate + (subject if has_subject else obj)).split())
            if not set(text.split()) - named - _FILLER_WORDS - {"user"}:
                by_predicate.append(fact)
    return exact or both_ends or by_predicate


def memory_event(
    event_type: str,
    status: str,
    fact: Dict[str, Any],
    detail: Optional[str] = None,
) -> Dict[str, Any]:
    """Records what actually happened to a proposed write or revocation."""
    return {
        "event_id": uuid.uuid4().hex,
        "event_type": event_type,
        "status": status,
        "fact_id": fact.get("id") or fact.get("fact_id"),
        "subject": fact.get("subject"),
        "predicate": fact.get("predicate"),
        "object": fact.get("obj", fact.get("object")),
        "scope": fact.get("scope"),
        "detail": detail,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def merge_events(left: List[Dict[str, Any]], right: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Appends only unseen events.

    The extraction subgraph shares this channel with its parent and returns the full list it was
    given, so plain concatenation would double the history on every turn that writes.
    """
    merged: List[Dict[str, Any]] = []
    seen = set()
    for event in [*(left or []), *(right or [])]:
        key = event.get("event_id") or json.dumps(event, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            merged.append(event)
    return merged


def tool_outcome(message: Any) -> Dict[str, Any]:
    """Parses a memory tool's reply. Anything that is not a JSON object counts as an error."""
    content = getattr(message, "content", None)
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        payload = None
    if getattr(message, "status", "success") == "error" or not isinstance(payload, dict):
        return {"status": "error", "detail": str(content)[:300]}
    return payload
