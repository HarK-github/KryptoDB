"""Unified memory service: proposes, validates, lifecycle state transitions, and user controls."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from kryptodb.core.context import RequestContext, create_system_context
from kryptodb.core.memory.conflicts import ConflictAction, ConflictEngine
from kryptodb.core.memory.entity_names import normalize_entity_name, same_by_rule
from kryptodb.core.memory.entity_resolution import EntityResolver, NameQuestion
from kryptodb.core.memory.entity_summarizer import EntitySummarizer
from kryptodb.core.memory.models import MemoryRecord, MemoryStatus, idempotency_key
from kryptodb.core.memory.predicates import ALSO_KNOWN_AS, Cardinality, predicate_registry
from kryptodb.core.memory.sensitive import Sensitivity, contains_credential
from kryptodb.core.memory.write_policy import ApprovalRequiredError, WritePolicyViolation, validate_proposal
from kryptodb.core.ports import EventStore, MemoryStore
# Neo4j adapter is lazy-loaded inside MemoryService.__init__ to keep core/ decoupled from infrastructure.

logger = logging.getLogger("kryptodb.core.memory.service")


class MemoryService:
    """Unified application memory service managing durable semantic graph facts."""

    def __init__(
        self,
        store: Optional[MemoryStore] = None,
        event_store: Optional[EventStore] = None,
        conflict_engine: Optional[ConflictEngine] = None,
        client: Any = None,
        entity_summarizer: Optional[EntitySummarizer] = None,
        entity_resolver: Optional[EntityResolver] = None,
    ):
        # store is injected by the composition root (bootstrap.py:wire_services).
        # When store=None (module-level singleton at import time), the service is created
        # in an unconfigured state; any method call before wiring will raise RuntimeError.
        self.client = client
        self.store: Optional[MemoryStore] = store
        self.event_store: Optional[EventStore] = event_store or (store if isinstance(store, EventStore) else None)
        self.conflict_engine: Optional[ConflictEngine] = conflict_engine or (ConflictEngine(store) if store else None)
        self.entity_summarizer: Optional[EntitySummarizer] = entity_summarizer
        self.entity_resolver: Optional[EntityResolver] = entity_resolver

    def _require_store(self) -> MemoryStore:
        if self.store is None:
            raise RuntimeError(
                "MemoryService is not configured. "
                "Call wire_services() in kryptodb/bootstrap.py before serving requests."
            )
        return self.store

    def configure(
        self,
        store: MemoryStore,
        event_store: Optional[EventStore] = None,
        client: Any = None,
        entity_summarizer: Optional[EntitySummarizer] = None,
        entity_resolver: Optional[EntityResolver] = None,
    ) -> None:
        """Wire concrete store and optional summarizer/resolver into this singleton. Called from composition root."""
        self.store = store
        self.client = client
        self.event_store = event_store or (store if isinstance(store, EventStore) else None)
        if self.conflict_engine is None:
            self.conflict_engine = ConflictEngine(store)
        if entity_summarizer is not None:
            self.entity_summarizer = entity_summarizer
        if entity_resolver is not None:
            self.entity_resolver = entity_resolver

    @staticmethod
    def _resolve_write_scope(scope: str, context: RequestContext) -> str:
        """Returns the scope a fact is stored in, never a different one than was authorized.

        The only inference allowed: a caller that left the scope at "default" but holds exactly
        one other scope can only have meant that one.
        """
        scopes = frozenset(context.active_scopes)
        if scope != "default" or context.is_system or not scopes or scopes & {"*", "default"}:
            return scope
        if len(scopes) == 1:
            return next(iter(scopes))
        raise ValueError(
            f"Scope 'default' is not authorized; choose one of: {', '.join(sorted(scopes))}"
        )

    def _maybe_update_hub_summary(self, subject: str, scope: str, context: RequestContext, event_type: str) -> None:
        """Trigger event-driven EntitySummarizer when wired (never fails the primary write)."""
        if self.entity_summarizer is None or self.store is None:
            return
        try:
            incident_facts = self.store.list_incident_facts(subject, context, limit=25)
            profile_payload = self.entity_summarizer.on_fact_change(
                entity_id=subject.strip(),
                scope=scope,
                incident_facts=incident_facts,
                event_type=event_type,
            )
            if profile_payload is not None:
                self.store.save_entity_profile(subject.strip(), scope, profile_payload, context)
        except Exception as exc:
            logger.debug("EntitySummarizer update skipped for '%s': %s", subject, exc)

    def propose_memory(
        self,
        subject: str,
        predicate: str,
        obj: str,
        context: RequestContext,
        confidence: float = 1.0,
        description: Optional[str] = None,
        scope: str = "default",
        source_event_id: Optional[str] = None,
        quote_substring: Optional[str] = None,
        session_id: Optional[str] = None,
        bypass_conflict_check: bool = False,
        conversation: Optional[str] = None,
        replaces: Optional[str] = None,
        approved: bool = False,
        sensitivity: Any = None,
    ) -> MemoryRecord:
        """Core Verb: Propose a fact with validation, quotation check, and conflict supersession.

        conversation: what was said around the fact. Used to tell who or what its names mean, never stored.
        replaces: id of a fact about the same subject that this one makes untrue.
        approved: a person agreed to storing this fact, which health and identity facts need.

        If a name could mean a known entity and only the user can tell, the fact is stored under the
        name as given and the result's metadata has a "name_question".
        """
        self._require_store()
        # 1. Enforce write policy and quotation substring check
        found = validate_proposal(
            subject=subject,
            predicate=predicate,
            obj=obj,
            confidence=confidence,
            context=context,
            source_event_id=source_event_id,
            quote_substring=quote_substring,
            event_store=self.event_store,
            session_id=session_id or context.session_id,
            description=description,
            sensitivity=sensitivity,
        )
        if found != Sensitivity.NONE and not approved:
            raise ApprovalRequiredError(
                f"This is a {found.value} fact. Ask the person it is about, then send it again as approved."
            )

        norm_pred = predicate_registry.normalize(predicate)
        effective_scope = self._resolve_write_scope(scope, context)
        chat_id = session_id  # context.session_id can outlive a chat
        replaced = self._replaced_fact(replaces, effective_scope, context)

        written = {"subject_written": subject.strip(), "object_written": obj.strip()}
        is_default_description = description in (None, f"{subject} {predicate} {obj}", f"{subject} {norm_pred} {obj}")
        question: Optional[NameQuestion] = None
        if self.entity_resolver is not None:
            if norm_pred == ALSO_KNOWN_AS:
                subject, obj = self.entity_resolver.confirm_same(subject, obj, context, effective_scope, chat_id)
                written = {"subject_written": subject, "object_written": obj}
            else:
                subject, obj, question = self._resolve_names(
                    subject, norm_pred, obj, context, effective_scope, conversation or description, chat_id
                )
        if is_default_description:
            description = None  # rebuilt below from the names the fact is stored under

        result = self._store_fact(
            subject, norm_pred, obj, context, confidence, description, effective_scope, bypass_conflict_check,
            metadata={
                "source_event_id": source_event_id,
                "quote_substring": quote_substring,
                "session_id": chat_id,
                **written,
            },
        )
        # Saved first: if this fails, both facts are there and nothing is lost
        if (
            replaced and replaced.id != result.id and result.status == MemoryStatus.ACTIVE
            and normalize_entity_name(replaced.subject) == normalize_entity_name(result.subject)
        ):
            self.store.supersede(replaced.id, result.id, context)
        if question:
            result = result.model_copy(update={"metadata": {**result.metadata, "name_question": question.as_dict()}})
        return result

    def _replaced_fact(self, fact_id: Optional[str], scope: str, context: RequestContext) -> Optional[MemoryRecord]:
        if not fact_id:
            return None
        fact = self.store.get_fact(fact_id, context)
        return fact if fact and fact.scope == scope else None

    def _resolve_names(
        self,
        subject: str,
        predicate: str,
        obj: str,
        context: RequestContext,
        scope: str,
        conversation: Optional[str],
        chat_id: Optional[str],
    ) -> Tuple[str, str, Optional[NameQuestion]]:
        fact = f"{subject} {predicate.replace('_', ' ').lower()} {obj}"
        about = self.entity_resolver.resolve(subject, context, scope, fact, conversation, chat_id)
        if predicate == "STORED_FACT":  # the object is a note, not a name
            return about.entity, obj, about.question
        value = self.entity_resolver.resolve(obj, context, scope, fact, conversation, chat_id)
        if same_by_rule(about.entity, value.entity):
            if same_by_rule(about.entity, obj):
                raise WritePolicyViolation(f"'{subject}' and '{obj}' are names for the same entity.")
            return about.entity, obj.strip(), about.question
        return about.entity, value.entity, about.question or value.question

    def answer_name_question(
        self,
        name: str,
        options: List[str],
        same_as: Optional[str],
        context: RequestContext,
        scope: str = "default",
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Applies the user's answer to a "name_question": `name` is `same_as`, or none of the options."""
        self._require_store()
        if self.entity_resolver is None:
            raise ValueError("This storage mode does not compare names.")
        scope = self._resolve_write_scope(scope, context)
        chat_id = session_id  # context.session_id can outlive a chat
        if same_as is None:
            moved = sum(self.entity_resolver.confirm_different(name, other, context, scope) for other in options)
            return {"name": name, "same_as": None, "different_from": options, "facts_separated": moved}
        entity, alias = self.entity_resolver.confirm_same(
            name, same_as, context, scope, chat_id, only_this_chat=len(options) > 1 and chat_id is not None
        )
        fact = self._store_fact(
            entity, ALSO_KNOWN_AS, alias, context, 1.0, None, scope, False,
            metadata={"session_id": chat_id, "subject_written": entity, "object_written": alias},
        )
        return {"name": alias, "same_as": entity, "fact_id": fact.id}

    def _store_fact(
        self,
        subject: str,
        norm_pred: str,
        obj: str,
        context: RequestContext,
        confidence: float,
        description: Optional[str],
        effective_scope: str,
        bypass_conflict_check: bool,
        metadata: Dict[str, Any],
    ) -> MemoryRecord:
        """Writes a validated fact whose names are resolved, handling duplicates and older values."""
        version = 1
        previous_version_id = None
        status = MemoryStatus.ACTIVE
        metadata = {
            **metadata,
            "idempotency_key": idempotency_key(context.tenant_id, effective_scope, subject, norm_pred, obj),
        }

        # Single-transaction atomic first-write / supersede guard for Cardinality.ONE
        if (
            not bypass_conflict_check
            and predicate_registry.get_cardinality(norm_pred) == Cardinality.ONE
            and hasattr(self.store, "propose_atomic")
        ):
            atomic_record = MemoryRecord(
                id=f"fact-{uuid.uuid4().hex[:12]}",
                subject=subject.strip(),
                predicate=norm_pred,
                object=obj.strip(),
                description=description or f"{subject.strip()} {norm_pred} {obj.strip()}",
                scope=effective_scope,
                tenant_id=context.tenant_id,
                status=MemoryStatus.ACTIVE,
                version=1,
                previous_version_id=None,
                confidence=confidence,
                valid_from=context.now,
                source_agent_id=context.agent_id,
                metadata=metadata,
            )
            res = self.store.propose_atomic(
                subject_norm=normalize_entity_name(subject),
                predicate=norm_pred,
                object_norm=normalize_entity_name(obj),
                new_fact=atomic_record,
                context=context,
            )
            self._maybe_update_hub_summary(subject, effective_scope, context, "commit")
            return res

        # 2. Conflict evaluation (for Cardinality.MANY or stores without propose_atomic)
        if not bypass_conflict_check:
            eval_res = self.conflict_engine.evaluate(
                subject=subject,
                predicate=norm_pred,
                obj=obj,
                confidence=confidence,
                context=context,
                store=self.store,
            )

            if eval_res.action == ConflictAction.REFRESH_EXISTING:
                logger.info("Fact (%s, %s, %s) is an existing duplicate; refreshing.", subject, norm_pred, obj)
                existing = self.store.get_fact(eval_res.existing_fact_id, context)
                if existing:
                    return existing
                # Fallback to creating if lookup failed
                version = eval_res.version

            elif eval_res.action == ConflictAction.FLAG_CONFLICT:
                logger.info(
                    "Low-confidence proposal (%s, %s, %s, conf=%.2f) flagged as conflict against %s.",
                    subject, norm_pred, obj, confidence, eval_res.existing_fact_id,
                )
                status = MemoryStatus.PROPOSED
                previous_version_id = None
                version = eval_res.version

            elif eval_res.action == ConflictAction.SUPERSEDE_AND_CREATE:
                old_id = eval_res.supersede_fact_id
                previous_version_id = old_id
                version = eval_res.version

        new_record = MemoryRecord(
            id=f"fact-{uuid.uuid4().hex[:12]}",
            subject=subject.strip(),
            predicate=norm_pred,
            object=obj.strip(),
            description=description or f"{subject.strip()} {norm_pred} {obj.strip()}",
            scope=effective_scope,
            tenant_id=context.tenant_id,
            status=status,
            version=version,
            previous_version_id=previous_version_id,
            confidence=confidence,
            valid_from=context.now,
            source_agent_id=context.agent_id,
            metadata=metadata,
        )

        if previous_version_id:
            logger.info("Atomically superseding existing fact %s with new fact %s.", previous_version_id, new_record.id)
            if hasattr(self.store, "atomic_supersede"):
                res = self.store.atomic_supersede(previous_version_id, new_record, context)
                self._maybe_update_hub_summary(subject, effective_scope, context, "supersede")
                return res
            self.store.supersede(previous_version_id, new_record.id, context)
            res = self.store.write_fact(new_record, context)
            self._maybe_update_hub_summary(subject, effective_scope, context, "supersede")
            return res

        res = self.store.write_fact(new_record, context)
        self._maybe_update_hub_summary(subject, effective_scope, context, "commit")
        return res

    def write_fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        description: Optional[str] = None,
        scope: str = "default",
        tenant_id: str = "default",
        confidence: float = 1.0,
        valid_from: Optional[datetime] = None,
        valid_until: Optional[datetime] = None,
        source_agent_id: str = "agent-1",
        dataset_id: Optional[str] = None,
        bypass_conflict_check: bool = False,
    ) -> MemoryRecord:
        """Backward-compatible write helper creating context internally."""
        ctx = RequestContext.create(
            tenant_id=tenant_id,
            agent_id=source_agent_id,
            active_scopes=[scope],
            now=valid_from,
        )
        return self.propose_memory(
            subject=subject,
            predicate=predicate,
            obj=obj,
            context=ctx,
            confidence=confidence,
            description=description,
            scope=scope,
            bypass_conflict_check=bypass_conflict_check,
        )

    def get_memory(self, id: str, context: RequestContext) -> Optional[MemoryRecord]:
        """User control: fetch single memory by id."""
        return self._require_store().get_fact(id, context)

    def list_memories(
        self,
        context: RequestContext,
        user_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[MemoryRecord]:
        """User control: list memories belonging to the context/user."""
        store = self._require_store()
        if not hasattr(store, "list_facts"):
            logger.warning("%s does not support listing facts; returning none.", type(store).__name__)
            return []
        return store.list_facts(context, limit=limit, offset=offset)

    def correct_memory(
        self,
        id: str,
        new_value: str,
        context: RequestContext,
    ) -> MemoryRecord:
        """User control: correct a fact by superseding it with a new object value."""
        old_fact = self._require_store().get_fact(id, context)
        if not old_fact:
            raise ValueError(f"Memory with id '{id}' not found or inaccessible.")
        if contains_credential(new_value):
            raise WritePolicyViolation("Passwords, keys and card numbers are never stored in memory.")
        if old_fact.predicate == ALSO_KNOWN_AS:
            raise ValueError("Forget this name and add the right one instead.")

        written = new_value.strip()
        if self.entity_resolver is not None:
            new_value = self._resolve_names(
                old_fact.subject, old_fact.predicate, new_value, context, old_fact.scope, None, None
            )[1]
        new_fact_id = f"fact-{uuid.uuid4().hex[:12]}"
        new_record = old_fact.model_copy(
            update={
                "id": new_fact_id,
                "object": new_value.strip(),
                "description": f"{old_fact.subject} {old_fact.predicate} {new_value.strip()}",
                "version": old_fact.version + 1,
                "previous_version_id": old_fact.id,
                "status": MemoryStatus.ACTIVE,
                "valid_from": context.now,
                "valid_until": None,
                "metadata": {**old_fact.metadata, "object_written": written},
            }
        )
        if hasattr(self.store, "atomic_supersede"):
            return self.store.atomic_supersede(id, new_record, context)
        self.store.supersede(id, new_fact_id, context)
        return self.store.write_fact(new_record, context)

    def forget_memory(self, id: str, context: RequestContext) -> bool:
        """User control: permanently revoke a single memory. False if it was not found."""
        store = self._require_store()
        fact = store.get_fact(id, context) if self.entity_resolver is not None else None
        revoked = bool(store.revoke(id, context))
        if revoked and fact and fact.predicate == ALSO_KNOWN_AS:
            self.entity_resolver.confirm_different(fact.object, fact.subject, context, fact.scope)
        return revoked

    def forget_user(self, user_id: str, context: RequestContext) -> int:
        """User control (GDPR/privacy): permanently revoke all memories and events for a user."""
        return self._require_store().revoke_by_user(user_id, context)


    def revoke_fact(self, fact_id: str, tenant_id: str = "default", context: Optional[RequestContext] = None) -> bool:
        """Revokes a fact respecting the caller's RequestContext scopes (or system context when omitted)."""
        ctx = context or create_system_context(tenant_id=tenant_id)
        return self.forget_memory(fact_id, ctx)


memory_service = MemoryService()
