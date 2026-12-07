"""Neo4j implementation of EntityNameStore.

    (:EntityAlias {tenant_id, scope, key})-[:NAMES {kind, source, unchecked}]->(:Entity)

The unique key of EntityAlias is what makes two processes agree on a new name.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from kryptodb.core.memory.entity_names import name_key, normalize_entity_name
from kryptodb.core.memory.models import idempotency_key
from kryptodb.core.memory.predicates import ALSO_KNOWN_AS
from kryptodb.core.ports import KnownName, NameLink

logger = logging.getLogger("kryptodb.infrastructure.neo4j.entity_names")

LINKS_QUERY = """
UNWIND range(0, size($keys) - 1) AS position
MATCH (a:EntityAlias {tenant_id: $tenant_id, scope: $scope, key: $keys[position]})-[n:NAMES]->(e:Entity)
RETURN e.name AS entity, n.kind AS kind, coalesce(n.unchecked, false) AS unchecked
ORDER BY position, n.created_at
"""

# The alias side of "Robert ALSO_KNOWN_AS Bob" is a name, not an entity with facts of its own
KNOWN_NAMES_QUERY = """
MATCH (e:Entity)-[r:FACT]-(:Entity)
WHERE r.tenant_id = $tenant_id AND r.scope = $scope AND r.status = 'active'
  AND r.valid_from <= $now AND (r.valid_until IS NULL OR r.valid_until > $now)
  AND NOT (r.predicate = $also_known_as AND endNode(r) = e)
WITH DISTINCT e
RETURN e.name AS name,
       CASE WHEN $vector IS NULL OR e.embedding IS NULL THEN NULL
            ELSE 2 * vector.similarity.cosine(e.embedding, $vector) - 1 END AS similarity
"""

LOCK_ALIAS_QUERY = """
MERGE (a:EntityAlias {tenant_id: $tenant_id, scope: $scope, key: $key})
SET a.locked_at = $now
WITH a
OPTIONAL MATCH (a)-[n:NAMES {kind: 'own'}]->(e:Entity)
FOREACH (link IN CASE WHEN n IS NULL OR $unchecked THEN [] ELSE [n] END | SET link.unchecked = false)
RETURN e.name AS entity
LIMIT 1
"""

CREATE_OWN_LINK_QUERY = """
MATCH (a:EntityAlias {tenant_id: $tenant_id, scope: $scope, key: $key})
MERGE (e:Entity {norm_name: $norm_name, tenant_id: $tenant_id})
ON CREATE SET e.id = 'ent-' + replace(randomUUID(), '-', ''),
              e.name = $name,
              e.created_at = $now,
              e.updated_at = $now
CREATE (a)-[:NAMES {kind: 'own', source: 'rule', unchecked: $unchecked, created_at: $now}]->(e)
RETURN e.name AS entity
"""

# Names that stood for the alias's own entity now stand for the new one
LINK_QUERY = """
MATCH (target:Entity {norm_name: $entity, tenant_id: $tenant_id})
MERGE (a:EntityAlias {tenant_id: $tenant_id, scope: $scope, key: $key})
SET a.locked_at = $now
WITH a, target
OPTIONAL MATCH (a)-[own:NAMES {kind: 'own'}]->(old:Entity)
WHERE old <> target AND old.norm_name = $name
OPTIONAL MATCH (other:EntityAlias {tenant_id: $tenant_id, scope: $scope})-[n:NAMES]->(old)
WHERE other <> a AND n.kind <> 'own'
WITH a, target, own, collect(DISTINCT other) AS others, collect(DISTINCT n) AS outdated
FOREACH (o IN others | MERGE (o)-[m:NAMES]->(target)
         ON CREATE SET m.kind = 'weak', m.source = $source, m.created_at = $now)
FOREACH (n IN outdated | DELETE n)
FOREACH (o IN CASE WHEN own IS NULL THEN [] ELSE [own] END | DELETE o)
WITH a, target
OPTIONAL MATCH (a)-[replaced:NAMES]->(e:Entity)
WHERE $kind = 'strong' AND e <> target
DELETE replaced
WITH DISTINCT a, target
MERGE (a)-[link:NAMES]->(target)
ON CREATE SET link.created_at = $now
SET link.kind = $kind, link.source = $source, link.unchecked = false
"""

UNLINK_QUERY = """
MATCH (a:EntityAlias {tenant_id: $tenant_id, scope: $scope})-[n:NAMES]->(e:Entity {norm_name: $entity})
WHERE a.key IN $keys AND n.kind <> 'own'
DELETE n
"""

# Locks both entities, always in the same order
FACTS_TO_MOVE_QUERY = """
MATCH (e:Entity {tenant_id: $tenant_id})
WHERE e.norm_name IN [$source, $target]
WITH e ORDER BY e.norm_name
SET e.updated_at = $now
WITH collect(e) AS locked
MATCH (from:Entity {tenant_id: $tenant_id, norm_name: $source})-[r:FACT {tenant_id: $tenant_id, scope: $scope}]-(other:Entity)
WHERE r.status <> 'revoked' AND other.norm_name <> $target
  AND ($session_id IS NULL OR r.session_id = $session_id)
  AND NOT (r.predicate = $also_known_as AND endNode(r) = from)
RETURN DISTINCT r.id AS id, startNode(r) = from AS is_subject, from.name AS source_name,
       CASE WHEN startNode(r) = from THEN r.subject_written ELSE r.object_written END AS written
"""

MOVE_FACTS_QUERY = """
MATCH (from:Entity {tenant_id: $tenant_id, norm_name: $source}), (to:Entity {tenant_id: $tenant_id, norm_name: $target})
UNWIND $moves AS move
MATCH (from)-[r:FACT {id: move.id, tenant_id: $tenant_id}]-(other:Entity)
WITH to, r, other, move {.*, props: r {.*, idempotency_key: NULL}} AS move
DELETE r  // first, because the id of a fact is unique
WITH to, other, move
FOREACH (_ IN CASE WHEN move.is_subject THEN [1] ELSE [] END |
    CREATE (to)-[moved:FACT]->(other)
    SET moved = move.props, moved.subject_written = move.written)
FOREACH (_ IN CASE WHEN move.is_subject THEN [] ELSE [1] END |
    CREATE (other)-[moved:FACT]->(to)
    SET moved = move.props, moved.object_written = move.written)
"""

# After two entities became one: the same fact twice, or two values where only one can be current
RETIRE_DUPLICATES_QUERY = """
MATCH (e:Entity {tenant_id: $tenant_id, norm_name: $target})-[touching:FACT {tenant_id: $tenant_id, scope: $scope, status: 'active'}]-()
WITH DISTINCT startNode(touching) AS s
MATCH (s)-[r:FACT {tenant_id: $tenant_id, scope: $scope, status: 'active'}]->(o:Entity)
WITH s, r, CASE WHEN r.predicate IN $single_valued THEN '' ELSE o.norm_name END AS value
ORDER BY r.created_at DESC, r.id
WITH s, r.predicate AS predicate, value, collect(r) AS facts
WHERE size(facts) > 1
UNWIND facts[1..] AS old
SET old.status = 'superseded', old.valid_until = $now, old.recorded_to = $now, old.idempotency_key = NULL,
    old.superseded_by = facts[0].id
"""

# After one entity was taken apart: facts that were replaced only because of the mix-up
WRONGLY_REPLACED_QUERY = """
MATCH (s:Entity {tenant_id: $tenant_id})-[r:FACT {tenant_id: $tenant_id, scope: $scope, status: 'superseded'}]->(o:Entity)
WHERE s.norm_name IN [$source, $target] OR o.norm_name IN [$source, $target]
MATCH (s2:Entity {tenant_id: $tenant_id})-[by:FACT {tenant_id: $tenant_id, id: r.superseded_by}]->(o2:Entity)
WHERE (s2.norm_name IN [$source, $target] OR o2.norm_name IN [$source, $target])
  AND (s2 <> s OR (o2 <> o AND NOT r.predicate IN $single_valued AND by.id IN $moved))
RETURN r.id AS id, s.norm_name AS subject
ORDER BY r.created_at DESC
"""

RESTORE_QUERY = """
MATCH (s:Entity {tenant_id: $tenant_id, norm_name: $subject})-[r:FACT {id: $id, tenant_id: $tenant_id}]->(o:Entity)
WHERE NOT EXISTS {
    MATCH (s)-[current:FACT {tenant_id: $tenant_id, scope: $scope, predicate: r.predicate, status: 'active'}]->(value:Entity)
    WHERE r.predicate IN $single_valued OR value = o
}
SET r.status = 'active', r.valid_until = NULL, r.recorded_to = NULL, r.superseded_by = NULL
"""

CURRENT_WITHOUT_KEY_QUERY = """
MATCH (e:Entity {tenant_id: $tenant_id})-[r:FACT {tenant_id: $tenant_id, scope: $scope, status: 'active'}]-()
WHERE e.norm_name IN [$source, $target] AND r.idempotency_key IS NULL AND r.id IN $ids
RETURN DISTINCT r.id AS id, e.norm_name AS entity, startNode(r).name AS subject, r.predicate AS predicate, endNode(r).name AS object
"""

SET_KEYS_QUERY = """
UNWIND $facts AS fact
MATCH (:Entity {tenant_id: $tenant_id, norm_name: fact.entity})-[r:FACT {id: fact.id, tenant_id: $tenant_id}]-()
SET r.idempotency_key = fact.key
"""

NAMED_IN_TEXT_QUERY = """
MATCH (a:EntityAlias {tenant_id: $tenant_id})-[n:NAMES]->(e:Entity)
WHERE a.key IN $keys AND n.kind <> 'own' AND ($active_scopes IS NULL OR a.scope IN $active_scopes)
RETURN DISTINCT a.key AS key, e.id AS id, e.name AS name
"""

_MAX_ALIAS_WORDS = 5


class Neo4jEntityNames:
    def __init__(self, client: Any):
        self.client = client

    def _run(self, query: str, **params: Any) -> List[Dict[str, Any]]:
        records, _, _ = self.client.execute_query_with_retry(query, **params)
        return [dict(r) for r in records]

    def links(self, names: Sequence[str], tenant_id: str, scope: str) -> List[NameLink]:
        rows = self._run(LINKS_QUERY, keys=list(names), tenant_id=tenant_id, scope=scope)
        return [NameLink(r["entity"], r["kind"], r["unchecked"]) for r in rows]

    def known_names(
        self, tenant_id: str, scope: str, now: datetime, vector: Optional[List[float]] = None
    ) -> List[KnownName]:
        rows = self._run(
            KNOWN_NAMES_QUERY, tenant_id=tenant_id, scope=scope, now=now.isoformat(), vector=vector,
            also_known_as=ALSO_KNOWN_AS,
        )
        return [KnownName(r["name"], r["similarity"]) for r in rows]

    def claim(self, name: str, key: str, tenant_id: str, scope: str, now: datetime, unchecked: bool = False) -> str:
        params = {
            "name": name, "norm_name": normalize_entity_name(name), "key": key, "tenant_id": tenant_id,
            "scope": scope, "now": now.isoformat(), "unchecked": unchecked,
        }

        def work(tx: Any) -> str:
            entity = tx.run(LOCK_ALIAS_QUERY, params).single()["entity"]
            return entity or tx.run(CREATE_OWN_LINK_QUERY, params).single()["entity"]

        return self.client.execute_write_transaction(work)

    def link(self, name: str, entity: str, kind: str, source: str, tenant_id: str, scope: str, now: datetime) -> None:
        self._run(
            LINK_QUERY, name=normalize_entity_name(name), key=name_key(name), entity=normalize_entity_name(entity),
            kind=kind, source=source, tenant_id=tenant_id, scope=scope, now=now.isoformat(),
        )

    def unlink(self, name: str, entity: str, tenant_id: str, scope: str) -> None:
        self._run(
            UNLINK_QUERY, keys=[name_key(name), normalize_entity_name(name)], entity=normalize_entity_name(entity),
            tenant_id=tenant_id, scope=scope,
        )

    def move_facts(
        self,
        source: str,
        target: str,
        tenant_id: str,
        scope: str,
        now: datetime,
        single_valued: Sequence[str],
        written_as: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> int:
        params: Dict[str, Any] = {
            "source": normalize_entity_name(source), "target": normalize_entity_name(target), "tenant_id": tenant_id,
            "scope": scope, "now": now.isoformat(), "session_id": session_id, "single_valued": list(single_valued),
            "also_known_as": ALSO_KNOWN_AS,
        }
        if params["source"] == params["target"]:
            return 0

        def work(tx: Any) -> int:
            moves = []
            for fact in tx.run(FACTS_TO_MOVE_QUERY, params).data():
                written = fact["written"] or fact["source_name"]
                if written_as is not None and name_key(written) != name_key(written_as):
                    continue
                moves.append({"id": fact["id"], "is_subject": fact["is_subject"], "written": written})
            if not moves:
                return 0
            tx.run(MOVE_FACTS_QUERY, params, moves=moves).consume()
            changed = [m["id"] for m in moves]
            if written_as is None:
                tx.run(RETIRE_DUPLICATES_QUERY, params).consume()
            else:
                for fact in tx.run(WRONGLY_REPLACED_QUERY, params, moved=changed).data():
                    tx.run(RESTORE_QUERY, params, id=fact["id"], subject=fact["subject"]).consume()
                    changed = [*changed, fact["id"]]
            facts = tx.run(CURRENT_WITHOUT_KEY_QUERY, params, ids=changed).data()
            for fact in facts:
                fact["key"] = idempotency_key(tenant_id, scope, fact["subject"], fact["predicate"], fact["object"])
            tx.run(SET_KEYS_QUERY, params, facts=facts).consume()
            return len(moves)

        moved = self.client.execute_write_transaction(work)
        if moved:
            logger.info("Moved %d facts between two names of one entity in scope %s", moved, scope)
        return moved

    def named_in(self, text: str, tenant_id: str, active_scopes: Optional[Sequence[str]]) -> List[Dict[str, str]]:
        """Entities that a text mentions by another name, as {"key", "id", "name"}."""
        words = [w.strip(".,;:!?\"'()[]") for w in text.replace("'s ", " ").replace("’s ", " ").split()]
        keys = {
            name_key(" ".join(words[i:i + n]))
            for n in range(1, _MAX_ALIAS_WORDS + 1) for i in range(len(words) - n + 1)
        }
        return self._run(
            NAMED_IN_TEXT_QUERY, keys=sorted(keys - {""}), tenant_id=tenant_id,
            active_scopes=None if active_scopes is None else list(active_scopes),
        )
