from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from kryptodb.core.context import RequestContext
from kryptodb.core.filters import FilterBuilder
from kryptodb.infrastructure.audit_ledger import audit_ledger
from kryptodb.infrastructure.neo4j.client import neo4j_client
from kryptodb.infrastructure.neo4j.queries import (
    GRAPH_SNAPSHOT_EDGES_QUERY,
    GRAPH_SNAPSHOT_NODES_QUERY,
)
from kryptodb.interfaces.http.middleware.context import authorize_or_403, require_context

logger = logging.getLogger("kryptodb.interfaces.graph")

router = APIRouter(prefix="/graph", tags=["Graph"])


@router.get("/snapshot")
async def get_graph_snapshot(
    request: Request,
    agent_id: Optional[str] = Query(default=None),
    tenant_id: Optional[str] = Query(default=None),
    context: RequestContext = Depends(require_context),
):
    effective_tenant = tenant_id if (context.is_system and tenant_id) else (tenant_id or context.tenant_id)
    authorize_or_403(
        context,
        "graph:read",
        target_tenant=effective_tenant,
        audit_ledger=audit_ledger,
    )

    ctx = RequestContext.create(
        tenant_id=effective_tenant,
        agent_id=context.agent_id,
        active_scopes=context.active_scopes,
        is_system=context.is_system,
        role=context.role,
        permissions=context.permissions,
    )
    # An admin who names no tenant sees all of them
    all_tenants = context.role == "admin" and effective_tenant == "system"
    edge_filter, filter_params = FilterBuilder.build(
        ctx,
        alias="r",
        all_tenants=all_tenants,
    )

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    storage_mode = getattr(request.app.state, "storage_mode", os.getenv("KRYPTODB_STORAGE_MODE", "plaintext")).lower()
    is_encrypted_mode = storage_mode == "encrypted"
    enc_store = getattr(request.app.state, "encrypted_store", None) if is_encrypted_mode else None

    try:
        if is_encrypted_mode and enc_store is not None:
            from kryptodb.infrastructure.neo4j.encrypted_queries import LIST_ALL_ACTIVE_ENCRYPTED_FACTS_QUERY
            scopes_to_load = (
                [s for s in os.getenv("KRYPTODB_ENCRYPTED_SCOPES", "default,research,engineering").split(",") if s.strip()]
                if (context.is_system or "*" in context.active_scopes)
                else sorted(context.active_scopes)
            )
            node_map: Dict[str, Dict[str, Any]] = {}
            now_iso = ctx.now.isoformat()
            for sc in scopes_to_load:
                rows = enc_store._run_query(LIST_ALL_ACTIVE_ENCRYPTED_FACTS_QUERY, scope=sc, now=now_iso)
                for row in rows:
                    try:
                        rec = enc_store._decrypt_edge(row["props"])
                    except Exception:
                        continue
                    for ent_name in (rec.subject, rec.object):
                        nid = f"ent:{sc}:{ent_name.casefold()}"
                        if nid not in node_map:
                            node_map[nid] = {
                                "id": nid,
                                "name": ent_name,
                                "label": ent_name,
                                "kind": "Entity",
                                "type": "Entity",
                                "tenant_id": effective_tenant,
                                "embedding_status": "RAMVectorIndex (Encrypted)",
                                "is_encrypted": True,
                            }
                    edges.append({
                        "id": rec.id,
                        "source": f"ent:{sc}:{rec.subject.casefold()}",
                        "target": f"ent:{sc}:{rec.object.casefold()}",
                        "predicate": rec.predicate,
                        "description": rec.description,
                        "scope": rec.scope,
                        "confidence": rec.confidence,
                        "status": rec.status.value if hasattr(rec.status, "value") else str(rec.status),
                        "valid_from": rec.valid_from.isoformat() if rec.valid_from else None,
                        "valid_until": rec.valid_until.isoformat() if rec.valid_until else None,
                        "is_encrypted": True,
                    })
            nodes = list(node_map.values())
            return {"nodes": nodes, "edges": edges}

        if neo4j_client.check_health():
            res_nodes, _, _ = neo4j_client.execute_query_with_retry(
                # Entities are listed only if one of their facts is visible, so names don't leak across scopes
                GRAPH_SNAPSHOT_NODES_QUERY.replace("{filter_clause}", edge_filter),
                **{**filter_params, "tenant_id": None if all_tenants else effective_tenant},
            )
            for record in res_nodes:
                nodes.append({
                    "id": record["id"],
                    "name": record["name"],
                    "label": record["name"] or record["id"],
                    "kind": record["kind"] or "Entity",
                    "type": record["kind"] or "Entity",
                    "tenant_id": record["tenant_id"],
                    "embedding_status": "384-dim (Cosine)" if record["has_embedding"] else "Pending",
                    "is_encrypted": os.getenv("KRYPTODB_STORAGE_MODE", "plaintext").lower() == "encrypted",
                })

            edges_query = GRAPH_SNAPSHOT_EDGES_QUERY.replace("{filter_clause}", edge_filter)
            res_edges, _, _ = neo4j_client.execute_query_with_retry(
                edges_query,
                **filter_params,
            )
            for record in res_edges:
                edges.append({
                    "id": record["id"],
                    "source": record["source"],
                    "target": record["target"],
                    "tenant_id": record.get("tenant_id"),
                    "predicate": record["predicate"],
                    "description": record["description"],
                    "scope": record["scope"] or "default",
                    "confidence": record["confidence"] if record["confidence"] is not None else 1.0,
                    "status": record["status"] or "active",
                    "valid_from": str(record["valid_from"]) if record["valid_from"] else None,
                    "valid_until": str(record["valid_until"]) if record["valid_until"] else None,
                    "is_encrypted": os.getenv("KRYPTODB_STORAGE_MODE", "plaintext").lower() == "encrypted",
                })
    except Exception as exc:
        logger.warning("Error fetching Neo4j graph snapshot: %s", exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Graph storage unavailable")

    return {"nodes": nodes, "edges": edges}
