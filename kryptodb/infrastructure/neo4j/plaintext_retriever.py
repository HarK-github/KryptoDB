"""Plaintext GraphRAG retriever implementing core.ports.Retriever.

Encapsulates the full Hybrid RRF + 2-hop traversal + retrospective edges + rerank
pipeline for the plaintext (non-encrypted) storage mode.
Injected into RetrievalService by wire_services() in kryptodb/bootstrap.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, List, Optional

from kryptodb.core.context import RequestContext
from kryptodb.core.retrieval.hybrid_search import HybridSearchEngine
from kryptodb.core.retrieval.query import is_retrospective_query
from kryptodb.core.retrieval.ranking import AttributedMemoryResult, PathReranker
from kryptodb.core.retrieval.traversal import MultiHopTraverser
from kryptodb.infrastructure.neo4j.queries import RECORDED_BETWEEN_QUERY, SEMANTIC_FACTS_QUERY

logger = logging.getLogger("kryptodb.infrastructure.neo4j.plaintext_retriever")


class PlaintextNeo4jRetriever:
    """Plaintext GraphRAG pipeline implementing the core.ports.Retriever protocol.

    Pipeline:
      1. Hybrid RRF seed discovery (vector + BM25), and facts with a similar meaning if a real model is loaded
      2. 2-hop Cypher traversal with cycle/hub suppression
      3. Superseded edges, only when the query asks about past state
      4. Reranking by meaning and shared words
    """

    supports_history = True  # accepts include_superseded and recorded_since/recorded_until

    def __init__(
        self,
        hybrid_engine: HybridSearchEngine,
        traverser: MultiHopTraverser,
        reranker: PathReranker,
        client: Any,
        retrospective_query: str = "",
    ) -> None:
        self.hybrid_engine = hybrid_engine
        self.traverser = traverser
        self.reranker = reranker
        self.client = client
        self._retrospective_query = retrospective_query
        self.names: Any = None  # Neo4jEntityNames, to recognise entities by their other names

    def search(
        self,
        query: str,
        context: RequestContext,
        top_k: int = 10,
        max_hops: int = 2,
        relevance_cutoff: Optional[float] = None,
        include_superseded: bool = False,
        recorded_since: Optional[datetime] = None,
        recorded_until: Optional[datetime] = None,
    ) -> List[AttributedMemoryResult]:
        """Execute the full GraphRAG pipeline and return attributed, reranked results.

        With a recorded_since/recorded_until bound, the facts saved in that period are returned
        instead, replaced ones included. The query then only orders them, since a question like
        "what did I tell you yesterday?" names nothing to match.
        """
        if not query or not query.strip():
            return []
        if recorded_since or recorded_until:
            return self._search_recorded(query, context, top_k, recorded_since, recorded_until)

        from kryptodb.core.settings import settings

        dt_now = context.now or datetime.now(timezone.utc)
        tenant_id = context.tenant_id
        # None disables the scope filter in Cypher, so only an authorized wildcard may produce it.
        active_scopes = None if context.is_system else sorted(context.active_scopes)
        effective_cutoff = relevance_cutoff if relevance_cutoff is not None else settings.recall_relevance_cutoff
        effective_cap = top_k if top_k is not None else settings.recall_max_facts

        about_past = include_superseded or is_retrospective_query(query)
        known_as = self.names.named_in(query, tenant_id, active_scopes) if self.names else []
        if known_as:
            # "K8s" also has to find, and score, what is stored as "Kubernetes"
            query = " ".join(dict.fromkeys([query, *(entity["name"] for entity in known_as)]))

        # 1. Seed discovery via Hybrid RRF
        seeds = self.hybrid_engine.find_seed_entities(
            query=query,
            tenant_id=tenant_id,
            active_scopes=active_scopes,
            top_k=5,
        )
        if not seeds:
            seeds = self.hybrid_engine.find_semantic_fallback_seeds(
                query=query,
                tenant_id=tenant_id,
                active_scopes=active_scopes,
                top_k=5,
            )

        seeds = [{"id": e["id"], "name": e["name"]} for e in known_as] + seeds

        similar = self._similar_facts(query, tenant_id, active_scopes, about_past, effective_cutoff, dt_now)
        # The best of them are also starting points, to reach what is connected to them
        seeds += [
            {"id": p[f"{end}_id"], "name": p[f"{end}_name"]} for p in similar[:3] for end in ("source", "target")
        ]

        if not seeds:
            return []

        seed_ids = [s["id"] for s in seeds if "id" in s]
        seed_names = [s["name"] for s in seeds if "name" in s]

        # 2. Multi-hop traversal
        max_1hop = 10 if max_hops >= 1 else 0
        max_2hop = 15 if max_hops >= 2 else 0
        paths = self.traverser.traverse_from_seeds(
            seed_entity_ids=seed_ids,
            context=context,
            tenant_id=tenant_id,
            active_scopes=active_scopes,
            max_1hop=max_1hop,
            max_2hop=max_2hop,
            now=dt_now,
        )

        # 3. Superseded edges belong in the results only for questions about the past
        all_paths = paths
        if about_past:
            retro_paths = self._fetch_retrospective(seed_ids, seed_names, tenant_id, active_scopes)
            retro_edge_ids = {edge["edge_id"] for p in retro_paths for edge in p["path_edges"]}
            all_paths = retro_paths + [
                p for p in paths
                if not any(edge["edge_id"] in retro_edge_ids for edge in p["path_edges"])
            ]

        by_edge = {p["path_edges"][0]["edge_id"]: p for p in all_paths if p["hops"] == 1}
        for p in similar:
            known = by_edge.get(p["path_edges"][0]["edge_id"])
            if known:
                known["similarity"] = p["similarity"]
            else:
                all_paths.append(p)

        if not all_paths:
            return []

        # 4. Rerank
        ranked = self.reranker.rank_paths(
            query=query,
            paths=all_paths,
            top_k=effective_cap * 2,
            min_relevance_cutoff=effective_cutoff if effective_cutoff else 0.0,
            now=dt_now,
        )

        # Deduplicate by summary
        seen_summaries: set = set()
        deduped: List[AttributedMemoryResult] = []
        for r in ranked:
            norm = " ".join(r.summary.strip().casefold().split())
            if norm not in seen_summaries:
                seen_summaries.add(norm)
                deduped.append(r)

        return deduped[:effective_cap]

    def _similar_facts(
        self,
        query: str,
        tenant_id: str,
        active_scopes: Optional[List[str]],
        include_superseded: bool,
        min_similarity: float,
        now: datetime,
        limit: int = 15,
    ) -> List[dict]:
        """Facts whose meaning is close to the query, best first. Empty without a real embedding model."""
        embedder = self.hybrid_engine.embedder
        if not getattr(embedder, "is_semantic", False):
            return []
        records, _, _ = self.client.execute_query_with_retry(
            SEMANTIC_FACTS_QUERY,
            query_vec=embedder.embed(query),
            tenant_id=tenant_id,
            active_scopes=active_scopes,
            include_superseded=include_superseded,
            min_similarity=min_similarity,
            now=now.isoformat(),
            limit=limit,
        )
        paths = []
        for r in records:
            path = {**self._fact_path(r), "similarity": float(r["similarity"])}
            if not include_superseded:
                path["summary"] = f"{path['source_name']} {r['predicate']} {path['target_name']}"
            paths.append(path)
        return paths

    def _search_recorded(
        self,
        query: str,
        context: RequestContext,
        top_k: int,
        since: Optional[datetime],
        until: Optional[datetime],
    ) -> List[AttributedMemoryResult]:
        """Facts saved in a period. Errors propagate: an empty result must mean nothing was saved."""

        def stored_form(bound: Optional[datetime]) -> Optional[str]:
            return bound.astimezone(timezone.utc).isoformat() if bound else None  # compared as text

        records, _, _ = self.client.execute_query_with_retry(
            RECORDED_BETWEEN_QUERY,
            tenant_id=context.tenant_id,
            active_scopes=None if context.is_system else sorted(context.active_scopes),
            since=stored_form(since),
            until=stored_form(until),
            limit=max(top_k, 30),
        )
        return self.reranker.rank_paths(
            query=query, paths=[self._fact_path(r) for r in records], top_k=top_k, now=context.now
        )

    @staticmethod
    def _fact_path(r: Any) -> dict:
        """A one-fact path in the form the reranker expects."""
        s_name = r.get("s_name") or ""
        t_name = r.get("t_name") or ""
        pred = r.get("predicate") or ""
        status = r.get("status") or "active"
        return {
            "hops": 1,
            "source_id": r.get("s_id"),
            "source_name": s_name,
            "target_id": r.get("t_id"),
            "target_name": t_name,
            "summary": f"[status: {status}] {s_name} {pred} {t_name}",
            "confidence": float(r.get("confidence") or 1.0),
            "trust_weight": float(r.get("trust_weight") or 1.0),
            "created_at": r.get("created_at"),
            "path_edges": [{
                "hop": 1,
                "source": s_name,
                "predicate": pred,
                "target": t_name,
                "edge_id": r.get("edge_id"),
                "description": r.get("description"),
                "scope": r.get("scope", "default"),
                "confidence": float(r.get("confidence") or 1.0),
                "status": status,
                "valid_from": r.get("valid_from"),
                "valid_until": r.get("valid_until"),
            }],
        }

    def _fetch_retrospective(
        self,
        seed_ids: List[str],
        seed_names: List[str],
        tenant_id: str,
        active_scopes: Optional[List[str]],
        limit: int = 15,
    ) -> list:
        if not self._retrospective_query:
            return []
        if not self.client or (not getattr(self.client, "driver", None) and not hasattr(self.client, "execute_query_with_retry")):
            return []
        try:
            params = {
                "seed_ids": seed_ids,
                "seed_names": seed_names,
                "tenant_id": tenant_id,
                "active_scopes": active_scopes,
                "limit": limit,
            }
            if hasattr(self.client, "execute_query_with_retry"):
                records, _, _ = self.client.execute_query_with_retry(self._retrospective_query, **params)
            else:
                records, _, _ = self.client.driver.execute_query(self._retrospective_query, **params)

            return [self._fact_path(r) for r in records]
        except Exception as exc:
            logger.warning("Retrospective edge fetch failed: %s", exc)
            return []
