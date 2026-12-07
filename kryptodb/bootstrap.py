"""Composition root shared by every process that hosts KryptoDB services (HTTP daemon, MCP server).

Importing this module reads NEO4J_* and the key and audit database paths, so hosts must load
their environment first.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from kryptodb.core.context import create_system_context
from kryptodb.core.identity.authentication import authenticator
from kryptodb.infrastructure.audit_ledger import audit_ledger
from kryptodb.infrastructure.neo4j.client import neo4j_client
from kryptodb.infrastructure.neo4j.schema import ensure_schema

logger = logging.getLogger("kryptodb.bootstrap")


@dataclass(frozen=True)
class RuntimeServices:
    """Adapters created during wiring that a host process may need to reach directly."""

    storage_mode: str
    entity_summarizer: Any
    encrypted_store: Any = None
    encrypted_retrieval: Any = None
    plaintext_scanner: Any = None


def configured_storage_mode() -> str:
    return os.getenv("KRYPTODB_STORAGE_MODE", "plaintext").strip().lower()


def start_runtime(connect_retries: int = 15) -> RuntimeServices:
    """Loads policy, connects to Neo4j, ensures the schema and wires services. Raises if any fails."""
    loaded = authenticator.load_policy_file()
    if loaded:
        logger.info("Loaded %d agent policy entries from JSON policy file", loaded)

    if not neo4j_client.driver:
        neo4j_client.connect(retries=connect_retries)
    if not neo4j_client.check_health():
        raise RuntimeError("Neo4j is unreachable on startup; refusing to start.")

    report = ensure_schema(neo4j_client.driver)
    logger.info("Schema & Index initialization report: %s", report)
    return wire_services(configured_storage_mode())


def wire_services(storage_mode: str) -> RuntimeServices:
    """Sole composition root: wires all concrete adapters into the service singletons."""
    from kryptodb.core.embeddings.embedder import default_embedder
    from kryptodb.core.memory.memory_service import memory_service
    from kryptodb.core.retrieval.hybrid_search import configure_hybrid_search, hybrid_search_engine
    from kryptodb.core.retrieval.service import configure_retrieval_queries, retrieval_service
    from kryptodb.core.retrieval.traversal import configure_traversal
    from kryptodb.infrastructure.neo4j import queries as _q

    embedder: Any = default_embedder  # hashes: search then matches words only
    if os.getenv("KRYPTODB_USE_REAL_EMBEDDINGS", "0") == "1":
        from kryptodb.infrastructure.embeddings import LocalSentenceEmbedder

        embedder = LocalSentenceEmbedder()
    hybrid_search_engine.embedder = embedder

    # Inject Cypher query strings into core/ modules (zero infrastructure imports in core/ at module level)
    configure_hybrid_search(
        client=neo4j_client,
        queries={
            "HYBRID_VECTOR_ENTITY_QUERY": getattr(_q, "HYBRID_VECTOR_ENTITY_QUERY", ""),
            "HYBRID_FULLTEXT_ENTITY_QUERY": getattr(_q, "HYBRID_FULLTEXT_ENTITY_QUERY", ""),
            "SEMANTIC_SEED_FALLBACK_ENTITY_QUERY": getattr(_q, "SEMANTIC_SEED_FALLBACK_ENTITY_QUERY", ""),
            "SEMANTIC_SEED_FALLBACK_FACT_QUERY": getattr(_q, "SEMANTIC_SEED_FALLBACK_FACT_QUERY", ""),
        },
    )
    configure_traversal(
        traversal_1hop=getattr(_q, "TRAVERSAL_1HOP_QUERY", ""),
        traversal_2hop=getattr(_q, "TRAVERSAL_2HOP_EXPANSION_QUERY", ""),
    )
    configure_retrieval_queries(retrospective_query=getattr(_q, "RETROSPECTIVE_FACTS_QUERY", ""))

    if storage_mode == "encrypted":
        return _wire_encrypted_stack(memory_service, retrieval_service, embedder)
    return _wire_plaintext_stack(memory_service, retrieval_service, embedder)


def _active_llm() -> Any:
    """The model chosen for chat, looked up on each use because it can be switched at runtime."""
    from kryptodb.interfaces.http.routes.chat import get_active_llm

    return get_active_llm()


def _wire_plaintext_stack(memory_service: Any, retrieval_service: Any, embedder: Any) -> RuntimeServices:
    """Wire Neo4jMemoryStore + PlaintextNeo4jRetriever into the service singletons."""
    from kryptodb.core.memory.entity_resolution import EntityResolver
    from kryptodb.core.memory.entity_summarizer import EntitySummarizer
    from kryptodb.core.memory.name_judge import LLMNameJudge
    from kryptodb.core.retrieval.hybrid_search import hybrid_search_engine
    from kryptodb.core.retrieval.ranking import path_reranker
    from kryptodb.core.retrieval.traversal import multihop_traverser
    from kryptodb.infrastructure.neo4j.entity_names import Neo4jEntityNames
    from kryptodb.infrastructure.neo4j.plaintext_retriever import PlaintextNeo4jRetriever
    from kryptodb.infrastructure.neo4j.queries import RETROSPECTIVE_FACTS_QUERY
    from kryptodb.infrastructure.neo4j.store import Neo4jMemoryStore

    store = Neo4jMemoryStore(client=neo4j_client, embedder=embedder)
    multihop_traverser.client = neo4j_client
    retriever = PlaintextNeo4jRetriever(
        hybrid_engine=hybrid_search_engine,
        traverser=multihop_traverser,
        reranker=path_reranker,
        client=neo4j_client,
        retrospective_query=RETROSPECTIVE_FACTS_QUERY,
    )
    summarizer = EntitySummarizer(storage_mode="plaintext")
    names = Neo4jEntityNames(neo4j_client)
    retriever.names = names
    resolver = EntityResolver(store=store, names=names, judge=LLMNameJudge(_active_llm), embedder=embedder)

    memory_service.configure(
        store=store,
        client=neo4j_client,
        entity_summarizer=summarizer,
        entity_resolver=resolver,
    )
    retrieval_service.client = neo4j_client
    retrieval_service.retriever = retriever

    logger.info("KryptoDB plaintext storage mode active.")
    return RuntimeServices(storage_mode="plaintext", entity_summarizer=summarizer)


def _wire_encrypted_stack(memory_service: Any, retrieval_service: Any, embedder: Any = None) -> RuntimeServices:
    """Wire EncryptedNeo4jMemoryStore + EncryptedRetrievalService into the service singletons."""
    from kryptodb.core.embeddings.embedder import get_embedder
    from kryptodb.core.memory.entity_summarizer import EntitySummarizer
    from kryptodb.infrastructure.crypto.envelope import EnvelopeCipher
    from kryptodb.infrastructure.crypto.keyring import LocalKeyFileProvider
    from kryptodb.infrastructure.crypto.ram_vector_index import RAMVectorIndex
    from kryptodb.infrastructure.neo4j.encrypted_retrieval import EncryptedRetrievalService
    from kryptodb.infrastructure.neo4j.encrypted_store import EncryptedNeo4jMemoryStore
    from kryptodb.workers.plaintext_audit import PlaintextAuditScanner

    key_provider = LocalKeyFileProvider()  # fails closed if KRYPTODB_KEY_FILE is missing/invalid
    vector_index = RAMVectorIndex()
    embedder = embedder or get_embedder()
    embed_fn = embedder.embed

    enc_store = EncryptedNeo4jMemoryStore(
        client=neo4j_client,
        key_provider=key_provider,
        vector_index=vector_index,
        embed_fn=embed_fn,
        audit_ledger=audit_ledger,
    )
    enc_store.ensure_schema()

    enc_retrieval = EncryptedRetrievalService(
        store=enc_store,
        vector_index=vector_index,
        embed_fn=embed_fn,
    )

    # Rebuild RAM vector index for configured scopes on startup
    scopes_raw = os.getenv("KRYPTODB_ENCRYPTED_SCOPES", "default,research,engineering")
    sys_ctx = create_system_context()
    for scope in [s.strip() for s in scopes_raw.split(",") if s.strip()]:
        report = enc_retrieval.rebuild_index_for_scope(scope, sys_ctx)
        logger.info("Encrypted RAMVectorIndex rebuilt: %s", report)

    scanner = PlaintextAuditScanner(client=neo4j_client)

    # Wire services: use enc_retrieval's Retriever-protocol search() method
    summarizer = EntitySummarizer(cipher=EnvelopeCipher(key_provider), storage_mode="encrypted")
    memory_service.entity_resolver = None  # names are encrypted, so similar ones cannot be found
    memory_service.configure(
        store=enc_store,
        client=neo4j_client,
        entity_summarizer=summarizer,
    )
    retrieval_service.client = neo4j_client
    retrieval_service.retriever = enc_retrieval  # enc_retrieval.search() conforms to Retriever

    logger.warning(
        "Encrypted storage is experimental: listing facts, searching or revoking across several scopes, "
        "episodic events and forget-user are incomplete. Use plaintext mode for anything that matters."
    )
    logger.info("KryptoDB encrypted storage mode active (kid=%s)", key_provider.bundle.current_kid)
    return RuntimeServices(
        storage_mode="encrypted",
        entity_summarizer=summarizer,
        encrypted_store=enc_store,
        encrypted_retrieval=enc_retrieval,
        plaintext_scanner=scanner,
    )
