"""Decides which stored entity a name in a new fact means.

From cheapest to most expensive:
1. Names that differ only in case, articles, hyphens or a company ending are the same.
2. A strong alias ("Postgres" for "PostgreSQL") always applies.
3. Similar names, and weak aliases ("Bob" for "Bob Smith"), are put to a judge with the context.
4. If the judge is unsure the name stays separate and the user is asked.

Names are compared within the scope the fact is written to. Anyone who can read the result could
already read every name that led to it.
"""

from __future__ import annotations

import logging
import threading
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from kryptodb.core.context import RequestContext
from kryptodb.core.memory.entity_names import (
    fuller_name,
    is_part_of,
    is_short_form,
    is_speaker,
    name_key,
    names_something,
    normalize_entity_name,
    may_be_same,
    same_by_rule,
    similarity,
    versions,
)
from kryptodb.core.memory.name_judge import NameCandidate, NameJudge, Verdict
from kryptodb.core.memory.predicates import predicate_registry
from kryptodb.core.ports import Embedder, EntityNameStore, KnownName, MemoryStore, NameLink

logger = logging.getLogger("kryptodb.core.memory.entity_resolution")

USER_ENTITY = "User"
MAX_CANDIDATES = 5
FACTS_PER_CANDIDATE = 8
_MAX_REMEMBERED = 10_000


@dataclass(frozen=True)
class NameQuestion:
    """Something only the user can answer: is `name` one of `options`?"""

    name: str
    options: List[str]
    scope: str

    @property
    def text(self) -> str:
        if len(self.options) == 1:
            return f"Is {self.name} the same as {self.options[0]}?"
        return f"Who or what do you mean by {self.name}: {', '.join(self.options[:-1])} or {self.options[-1]}, or none of them?"

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "options": list(self.options), "scope": self.scope, "text": self.text}


@dataclass(frozen=True)
class Resolution:
    entity: str
    question: Optional[NameQuestion] = None


@dataclass(frozen=True)
class _Mention:
    name: str
    fact: str
    conversation: Optional[str]
    session_id: Optional[str]
    context: RequestContext
    scope: str

    @property
    def place(self) -> Tuple[str, str]:
        return self.context.tenant_id, self.scope


@dataclass
class _Remembered:
    """What a name was found to mean in one chat, and which others were considered."""

    entity: str
    considered: FrozenSet[str] = field(default_factory=frozenset)


class EntityResolver:
    def __init__(
        self,
        store: MemoryStore,
        names: EntityNameStore,
        judge: Optional[NameJudge] = None,
        embedder: Optional[Embedder] = None,
    ):
        self.store = store
        self.names = names
        self.judge = judge
        self.embedder = embedder
        # One new name at a time per scope: facts of one message arrive in parallel and share names.
        # Other processes are kept in step by the unique key behind EntityNameStore.claim.
        self._locks = [threading.RLock() for _ in range(64)]
        self._chats: "OrderedDict[tuple, _Remembered]" = OrderedDict()
        self._chats_lock = threading.Lock()

    def _lock(self, tenant_id: str, scope: str) -> Any:
        return self._locks[hash((tenant_id, scope)) % len(self._locks)]

    # ── Resolving a name ───────────────────────────────────────────────────

    def resolve(
        self,
        name: str,
        context: RequestContext,
        scope: str,
        fact: str = "",
        conversation: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Resolution:
        """`conversation` is what was said around the fact, `session_id` the chat it came from."""
        clean = " ".join(name.split())
        if is_speaker(clean):
            return Resolution(USER_ENTITY)
        if not names_something(clean) or normalize_entity_name(clean) == USER_ENTITY.lower():
            return Resolution(clean)

        mention = _Mention(clean, fact, conversation, session_id, context, scope)
        settled = self._settled(self._links(mention))
        if settled:
            return Resolution(settled)
        with self._lock(*mention.place):
            links = self._links(mention)  # another fact may have settled it while this one waited
            settled = self._settled(links)
            return Resolution(settled) if settled else self._decide(mention, links)

    def _links(self, mention: _Mention) -> List[NameLink]:
        spellings = list(dict.fromkeys((normalize_entity_name(mention.name), name_key(mention.name))))
        found = self.names.links(spellings, *mention.place)
        # "Acme Inc." and "Acme Ltd." have the same key but are not the same by rule
        return [link for link in found if link.kind != "own" or same_by_rule(mention.name, link.entity)]

    def _settled(self, links: List[NameLink]) -> Optional[str]:
        strong = next((link.entity for link in links if link.kind == "strong"), None)
        if strong or any(link.kind == "weak" for link in links):
            return strong
        own = next((link for link in links if link.kind == "own"), None)
        return own.entity if own and not (own.unchecked and self.judge) else None

    def _decide(self, mention: _Mention, links: List[NameLink]) -> Resolution:
        own = next((link for link in links if link.kind == "own"), None)
        confirmed = {link.entity for link in links if link.kind == "weak"}
        known = self.names.known_names(*mention.place, mention.context.now, self._vector(mention.name))

        if not own and not confirmed:
            alike = [k.name for k in known if same_by_rule(mention.name, k.name)]
            if alike:  # stored before names were registered
                exact = [n for n in alike if normalize_entity_name(n) == normalize_entity_name(mention.name)]
                return Resolution(self._claim((exact or alike)[0], mention))

        own_name = own.entity if own else None
        candidates = self._candidates(mention.name, known, confirmed, skip=None if confirmed else own_name)
        if not candidates:
            return Resolution(own_name or self._claim(mention.name, mention))

        remembered = self._recall(mention, candidates)
        if remembered:
            return Resolution(remembered)

        judgement = self.judge(
            mention.name, mention.fact, mention.conversation,
            [NameCandidate(c, self._facts(c, mention), c in confirmed) for c in candidates],
        ) if self.judge else None

        if judgement is None:
            if confirmed and len(candidates) == 1:
                return Resolution(candidates[0])  # the only thing the name has ever meant
            return Resolution(own_name or self._claim(mention.name, mention, unchecked=True))

        if judgement.verdict == Verdict.SAME and judgement.entity:
            entity = self._merge(mention, judgement.entity, own, judgement.always)
            self._remember(mention, entity, candidates)
            return Resolution(entity)

        entity = self._claim(mention.name, mention)
        self._remember(mention, entity, candidates)
        options = [o for o in judgement.possible if normalize_entity_name(o) != normalize_entity_name(entity)]
        if judgement.verdict == Verdict.UNSURE and options:
            return Resolution(entity, NameQuestion(mention.name, options, mention.scope))
        return Resolution(entity)

    def _vector(self, name: str) -> Optional[List[float]]:
        if not getattr(self.embedder, "is_semantic", False):
            return None
        try:
            return self.embedder.embed(name)
        except Exception as exc:
            logger.warning("Could not embed a name, comparing by spelling only: %s", exc)
            return None

    @staticmethod
    def _candidates(name: str, known: Sequence[KnownName], confirmed: set, skip: Optional[str]) -> List[str]:
        """Known names that could mean the same, the most likely first."""
        endings = Counter(name_key(k.name).split()[-1] for k in known if name_key(k.name))
        scored = []
        for k in known:
            if k.name == skip or k.name == USER_ENTITY or not names_something(k.name):
                continue
            if k.name in confirmed or same_by_rule(name, k.name):
                scored.append((1.0, k.name))
                continue
            found = similarity(name, k.name, k.similarity, endings[name_key(k.name).split()[-1]] <= 3)
            if found:
                scored.append((found.score, k.name))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [n for _, n in scored[:MAX_CANDIDATES]]

    def _facts(self, entity: str, mention: _Mention) -> List[str]:
        facts = self.store.list_incident_facts(
            entity, self._within_scope(mention.context, mention.scope), limit=FACTS_PER_CANDIDATE
        )
        return [f"{f['subject']} {str(f['predicate']).replace('_', ' ').lower()} {f['object']}" for f in facts]

    @staticmethod
    def _within_scope(context: RequestContext, scope: str) -> RequestContext:
        return RequestContext.create(
            tenant_id=context.tenant_id, agent_id=context.agent_id, active_scopes=[scope], now=context.now
        )

    def _claim(self, name: str, mention: _Mention, unchecked: bool = False) -> str:
        """Registers the name for a new entity, or returns the entity that got there first."""
        tenant_id, scope = mention.place
        now = mention.context.now
        entity = self.names.claim(name, name_key(name), tenant_id, scope, now, unchecked)
        if not same_by_rule(name, entity):
            entity = self.names.claim(name, normalize_entity_name(name), tenant_id, scope, now, unchecked)
        return entity

    def _merge(self, mention: _Mention, entity: str, own: Optional[NameLink], always: bool) -> str:
        """Applies "this name is that entity" and returns the name to store the fact under."""
        if same_by_rule(mention.name, entity):
            return entity
        tenant_id, scope = mention.place
        now = mention.context.now
        strong = always and not is_part_of(mention.name, entity) and not is_part_of(entity, mention.name)
        kind = "strong" if strong and versions(mention.name) == versions(entity) else "weak"
        if fuller_name(entity, mention.name) == mention.name:
            # "Bob" was stored first and turns out to be "Bob Smith"
            target = self._claim(mention.name, mention)
            self._move(entity, target, tenant_id, scope, now)
            self.names.link(entity, target, kind, "ai", tenant_id, scope, now)
            return target
        if own and own.unchecked:
            self._move(own.entity, entity, tenant_id, scope, now)
        self.names.link(mention.name, entity, kind, "ai", tenant_id, scope, now)
        return entity

    def _move(self, source: str, target: str, tenant_id: str, scope: str, now: Any, **limits: Any) -> int:
        return self.names.move_facts(
            source, target, tenant_id, scope, now, single_valued=predicate_registry.single_valued(), **limits
        )

    # ── What a name meant earlier in the same chat ─────────────────────────

    @staticmethod
    def _chat_key(name: str, context: RequestContext, scope: str, session_id: str) -> tuple:
        return context.tenant_id, context.agent_id, session_id, scope, name_key(name)

    def _recall(self, mention: _Mention, candidates: List[str]) -> Optional[str]:
        if not mention.session_id:
            return None
        key = self._chat_key(mention.name, mention.context, mention.scope, mention.session_id)
        with self._chats_lock:
            found = self._chats.get(key)
        if not found or not set(candidates) <= found.considered:
            return None
        said = f" {name_key(mention.conversation or '')} "
        others = (c for c in candidates if c != found.entity and not same_by_rule(c, mention.name))
        if any(name_key(other) in said for other in others):
            return None  # the chat has come to someone else the name could mean
        return found.entity

    def _remember(self, mention: _Mention, entity: str, candidates: Sequence[str]) -> None:
        if not mention.session_id:
            return
        key = self._chat_key(mention.name, mention.context, mention.scope, mention.session_id)
        with self._chats_lock:
            self._chats[key] = _Remembered(entity, frozenset(candidates) | {entity})
            self._chats.move_to_end(key)
            while len(self._chats) > _MAX_REMEMBERED:
                self._chats.popitem(last=False)

    def _forget_chats(self, context: RequestContext, scope: str, *names: str) -> None:
        keys = {name_key(n) for n in names}
        with self._chats_lock:
            for k in [k for k in self._chats if (k[0], k[3]) == (context.tenant_id, scope) and k[4] in keys]:
                del self._chats[k]

    # ── What the user says about names ─────────────────────────────────────

    def confirm_same(
        self,
        a: str,
        b: str,
        context: RequestContext,
        scope: str,
        session_id: Optional[str] = None,
        only_this_chat: bool = False,
    ) -> Tuple[str, str]:
        """Records that two names mean the same. Returns (entity, alias).

        only_this_chat leaves facts from other chats alone: if several people are called Bob, those
        may have meant another one.
        """
        a, b = " ".join(a.split()), " ".join(b.split())
        if USER_ENTITY.lower() in (normalize_entity_name(a), normalize_entity_name(b)) or is_speaker(a) or is_speaker(b):
            raise ValueError("The user's own name is a fact about the user, not another name for an entity.")
        if not (names_something(a) and names_something(b)):
            raise ValueError("Both must be names.")
        if same_by_rule(a, b):
            raise ValueError(f"'{a}' and '{b}' are already treated as the same name.")
        if versions(a) and versions(b) and versions(a) != versions(b):
            raise ValueError(f"'{a}' and '{b}' are different versions.")

        tenant_id, now = context.tenant_id, context.now
        with self._lock(tenant_id, scope):
            known = {name_key(k.name) for k in self.names.known_names(tenant_id, scope, now)}
            if name_key(b) in known and name_key(a) not in known:
                a, b = b, a
            entity = fuller_name(a, b)
            alias = b if entity == a else a
            mention = _Mention(entity, "", None, session_id, context, scope)
            settled = self._settled(self._links(mention))
            entity = settled or self._claim(entity, mention)
            if same_by_rule(entity, alias):  # they were linked the other way round
                return entity, b if same_by_rule(entity, a) else a
            self._move(alias, entity, tenant_id, scope, now, session_id=session_id if only_this_chat else None)
            strong = is_short_form(alias, entity) and may_be_same(entity, alias)
            self.names.link(alias, entity, "strong" if strong else "weak", "user", tenant_id, scope, now)
            self._forget_chats(context, scope, alias, entity)
            if session_id:
                mention = _Mention(alias, "", None, session_id, context, scope)
                every = self.names.known_names(tenant_id, scope, now)
                self._remember(mention, entity, self._candidates(alias, every, {entity}, skip=None))
            return entity, alias

    def confirm_different(self, a: str, b: str, context: RequestContext, scope: str) -> int:
        """Records that two names mean different things, and takes apart what was merged.

        Returns how many facts went back to the name they were written with.
        """
        a, b = " ".join(a.split()), " ".join(b.split())
        if same_by_rule(a, b):
            raise ValueError(f"'{a}' and '{b}' are the same name.")
        tenant_id, now = context.tenant_id, context.now
        moved = 0
        with self._lock(tenant_id, scope):
            for alias, entity in ((a, b), (b, a)):
                mention = _Mention(alias, "", None, None, context, scope)
                linked = any(link.kind != "own" and same_by_rule(link.entity, entity) for link in self._links(mention))
                if linked:
                    self.names.unlink(alias, entity, tenant_id, scope)
                own = self._claim(alias, mention)
                if linked:
                    moved += self._move(entity, own, tenant_id, scope, now, written_as=alias)
            self._forget_chats(context, scope, a, b)
        return moved
