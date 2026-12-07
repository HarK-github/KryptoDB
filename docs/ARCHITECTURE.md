# KryptoDB: Complete System Architecture Specification

**Version:** 2.0.0  
**Classification:** Authoritative Technical Architecture Reference  
**Last Updated:** November 2026 (Phase 9 Complete)

---

## 1. Executive Overview

**KryptoDB** is an enterprise-grade, high-performance graph memory and GraphRAG substrate designed specifically for autonomous AI agents and multi-agent coordination. Built upon **Neo4j 5.x**, **Python 3.12+**, and **FastMCP/FastAPI**, KryptoDB bridges the gap between unstructured conversational state and persistent, verifiable knowledge graphs.

### Key Capabilities
- **Dual Ingress Layer**: Unified Model Context Protocol (FastMCP) tools for LLMs alongside high-throughput REST APIs for web/microservices.
- **Bi-Temporal Memory Lifecycle**: First-class tracking of real-world assertion validity (`valid_from` $\le$ now $<$ `valid_until`) and database transaction time (`created_at`).
- **Dynamic Schema Evolution**: Novel predicates are dynamically classified into cardinality rules (`Cardinality.ONE` vs `Cardinality.MANY`) at runtime.
- **Hybrid Reciprocal Rank Fusion (RRF)**: 384-dimensional cosine vector similarity search executed in parallel with Lucene BM25 fulltext search, fused with rank reciprocity ($k=60$) and semantic vector seed fallback.
- **Cycle-Safe Multi-Hop Traversal**: Bounded 1-to-2 hop associative Cypher graph traversal with explicit cycle suppression ($s \ne t \land s \ne \text{mid} \land \text{mid} \ne t$) and hub degree control ($\le 50$).
- **Scale-Harmonized Composite Reranking**: Relevance by shared words or meaning, mean edge confidence, recency decay, and hop penalties.
- **Single Choke Point Multitenancy**: Strict enforcement of `tenant_id`, allowed scopes, active lifecycle status, and temporal validity through `RequestContext` and `FilterBuilder`.
- **Human-in-the-Loop (HITL) Gating**: LangGraph state machine interrupts on sensitive scopes (`CONFIDENTIAL`, `RESTRICTED`), backed by durable checkpointers and rejection auditing.
- **Real-Time WebGL Visualizer**: Next.js 16 / React 19 interface with 3D Earth Graph, Sigma.js ForceAtlas2 graph physics, and animated particle retrieval paths.

---

## 2. High-Level System Architecture

KryptoDB strictly adheres to **Hexagonal Architecture (Ports and Adapters)**, completely isolating domain logic from protocols, drivers, and external frameworks.

```mermaid
flowchart TD
    subgraph Consumers ["Consumers & Agents"]
        Agent_Claude["Claude Desktop / Windsurf / Cursor"]
        Agent_LangGraph["Autonomous LangGraph Agents"]
        External_Apps["Microservices & External Apps"]
        Web_UI["Next.js WebGL Playground (ui/)"]
    end

    subgraph Ingress ["Dual Ingress Layer (kryptodb/interfaces/)"]
        MCP_Server["FastMCP Protocol Server<br/>(kryptodb/interfaces/mcp/server.py)"]
        REST_API["FastAPI REST & WebSocket Gateway<br/>(kryptodb/interfaces/http/)"]
        Middleware["Context Middleware<br/>(X-Tenant-ID, X-Scopes, Bearer Auth)"]
    end

    subgraph CoreSecurity ["Security, Policy & Filter Choke Point"]
        PolicyEngine["PolicyEngine & Authenticator<br/>(RBAC, persistent SQLite api_keys.db)"]
        RequestContext["RequestContext<br/>(tenant, agent, role, scopes, perms, is_system)"]
        FilterBuilder["FilterBuilder<br/>(Cypher WHERE clause choke point)"]
    end

    subgraph CoreDomain ["Application Core Services (kryptodb/core/)"]
        MemSvc["MemoryService<br/>(propose, correct, revoke, forget_user)"]
        RetSvc["RetrievalService<br/>(hybrid_search, traversal, reranking)"]
        TurnAnalyzer["TurnAnalyzer<br/>(discourse decomposition, typed segments)"]
        DeltaExtractor["DeltaExtractor<br/>(stateful mutations & temporal math)"]
        EntityResolver["EntityResolver<br/>(conservative alias & coreference matching)"]
        WritePolicy["WritePolicy<br/>(quote verification, source validation)"]
        ConflictEngine["ConflictEngine<br/>(cardinality supersession)"]
        EpisodicSvc["Episodic Layer<br/>(events & session summaries)"]
    end

    subgraph Ports ["Core Protocols (kryptodb/core/ports.py)"]
        Port_Mem["MemoryStore Protocol<br/>(incl. propose_atomic)"]
        Port_Ret["Retriever Protocol<br/>(PlaintextNeo4jRetriever / EncryptedRetrievalService)"]
        Port_Evt["EventStore Protocol"]
        Port_Emb["Embedder Protocol"]
        Port_Rer["Reranker Protocol"]
    end

    subgraph Infrastructure ["Infrastructure & Storage (kryptodb/infrastructure/)"]
        Neo4j_Store["Neo4jMemoryStore / EncryptedNeo4jMemoryStore"]
        Neo4j_Ret["PlaintextNeo4jRetriever / EncryptedRetrievalService"]
        Neo4j_Queries["Centralized Cypher Repository<br/>(kryptodb/infrastructure/neo4j/queries.py)"]
        Neo4j_DB[("Neo4j 5.x Graph Database<br/>• Entity & Fact Vector Indexes<br/>• Fulltext Lucene Indexes")]
        Redis_DB[("Redis 7.x Queue / Cache")]
        Sentence_Emb["LocalSentenceEmbedder<br/>(kryptodb/infrastructure/embeddings/sentence_transformer.py)"]
    end

    Consumers --> Ingress
    Ingress --> Middleware
    Middleware --> RequestContext
    RequestContext --> CoreDomain
    CoreDomain --> FilterBuilder
    CoreDomain --> Ports
    Ports --> Neo4j_Store
    Ports --> Neo4j_Ret
    Neo4j_Store --> Neo4j_Queries
    Neo4j_Ret --> Neo4j_Queries
    Neo4j_Queries --> Neo4j_DB
    Ports --> Redis_DB
    Ports --> Sentence_Emb
```

---

## 3. Subsystem Breakdown

### 3.1. Security & The Choke Point Architecture

Every request flowing into KryptoDB is parsed into an immutable, frozen [`RequestContext`](../kryptodb/core/context.py).

#### The RequestContext Dataclass
- `tenant_id`: Mandatory tenant boundary.
- `agent_id`: Identifier of the calling autonomous agent.
- `user_id`: Optional subject identifier for GDPR compliance and user data revocation.
- `session_id`: Conversation thread or session identifier.
- `active_scopes`: `FrozenSet[str]` defining allowed authorization scopes (e.g., `["default", "research", "PROJECT:kryptodb"]`).
- `now`: Strict timezone-aware UTC datetime anchoring all temporal evaluations.
- `is_system`: Bypass flag for privileged administrative indexing and maintenance.

#### The FilterBuilder Guarantee
[`FilterBuilder.build(context, alias="r")`](../kryptodb/core/filters.py) is the **single choke point** through which all Cypher read and search queries must pass. It returns a parameterized Cypher clause:
```cypher
r.tenant_id = $tenant_id
AND r.status = 'active'
AND r.valid_from <= $now
AND (r.valid_until IS NULL OR r.valid_until > $now)
AND r.scope IN $active_scopes
```
If an unauthorized caller provides no active scopes, `FilterBuilder` emits `"1 = 0"`, guaranteeing zero-leakage security at the database level.

---

### 3.2. Memory Management Subsystem

The memory subsystem transforms conversational turns into structured, cardinality-checked, verifiable knowledge graph triples.

```mermaid
sequenceDiagram
    autonumber
    participant U as User / Agent
    participant TA as TurnAnalyzer
    participant WP as WritePolicy
    participant ER as EntityResolver
    participant DE as DeltaExtractor
    participant MS as MemoryService
    participant CE as ConflictEngine
    participant NS as Neo4jMemoryStore

    U->>TA: Ingest conversational message
    TA->>TA: Decompose into typed segments (STATEMENT, QUESTION, etc.)
    TA-->>WP: Durable statements only
    WP->>WP: Validate source=user, quote exact substring, reject placeholders
    WP->>ER: Resolve subject and object entities
    ER-->>DE: Canonical entity names + active state priors
    DE->>DE: Compute additions, mutations, or temporal shifts
    DE->>MS: Propose memory record
    MS->>CE: Check PredicateRegistry cardinality (ONE vs MANY)
    CE->>NS: If Cardinality.ONE: atomically supersede existing active fact
    CE->>NS: Write new active MemoryRecord
    NS-->>U: Return committed MemoryRecord with ID and citation
```

#### Core Components
1. **[`TurnAnalyzer`](../kryptodb/core/memory/turn_analysis.py)**: Breaks complex user inputs into discourse segments (`STATEMENT`, `QUESTION`, `PREFERENCE`, `OPINION`, `COMMAND`, `CHITCHAT`). Questions are routed to retrieval queries and never marked as durable.
2. **[`WritePolicy`](../kryptodb/core/memory/write_policy.py)**: Enforces write integrity:
   - Verbatim quote substring verification against raw turn text.
   - Rejection of synthetic/placeholder entities (`Object`, `None`, `Unknown`, `value`).
   - Rejection of non-user source roles (preventing assistant hallucination feedback).
   - Rejection of speculative or hypothetical statements.
   - Refusal of passwords, keys and card numbers; approval for health and ID facts ([`sensitive.py`](../kryptodb/core/memory/sensitive.py)).
3. **[`DeltaExtractor`](../kryptodb/core/memory/delta_extractor.py)**: Takes active entity subgraph priors and conversation history to extract relative deltas (e.g., database upgrades, date shifts like *"push back 10 days"*, and pronoun coreferences).
4. **[`EntityResolver`](../kryptodb/core/memory/entity_resolution.py)**: Decides which entity a name means, within the scope being written to:
   - Names that differ only in case, articles, hyphens or company endings are the same, by [rule](../kryptodb/core/memory/entity_names.py). Different version numbers never are.
   - Similar names (spelling, meaning, initials) are only candidates. The [`LLMNameJudge`](../kryptodb/core/memory/name_judge.py) sees the conversation and the stored facts and answers same, different or unsure.
   - Unsure, or no model: the names stay separate. If unsure, the user is asked, and the answer is remembered.
   - Full aliases ("K8s") always apply. Part of a name or a nickname ("Bob") is checked again in each chat.
   - Every fact keeps the name as written, so a wrong merge can be undone.
5. **[`EntitySummarizer`](../kryptodb/core/memory/entity_summarizer.py)**: Event-driven Hub Entity Summarizer triggered on `commit` / `supersede` / `revoke` when active degree $\ge$ `KRYPTODB_HUB_SUMMARY_MIN_DEGREE` (default `3`), producing an `EntityProfile` sealed via `EnvelopeCipher` (`AAD = kdb:v1:{scope}:{entity_id}:profile`) in encrypted mode.
5. **[`PredicateRegistry`](../kryptodb/core/memory/predicates.py)**: Manages semantic predicates and cardinality:
   - **`Cardinality.ONE` (Functional)**: e.g., `LIVES_IN`, `WORKS_FOR` (per ADR 0002), `RUNS_ENGINE`, `LEAD_ARCHITECT`, `DEPLOYED_ON`. New incoming higher-confidence facts supersede older active facts.
   - **`Cardinality.MANY` (Relational)**: e.g., `MEMBER_OF`, `CONTRIBUTES_TO`, `OWNS`, `HAS_SKILL`, `USES`. Multiple target entities coexist. One of them is replaced only if the message says that it changed.
   - **Dynamic Schema Evolution**: Unseen predicates are auto-registered with `Cardinality.MANY` or inferred cardinality without schema crashes.
6. **[`ConflictEngine`](../kryptodb/core/memory/conflicts.py)**: Detects contradictions between existing active facts and new proposals, executing atomic supersession transitions.
7. **[`RejectionStore`](../kryptodb/core/memory/rejection_store.py)**: Tracks human reviewer rejections by hash `(agent_id, subject, predicate, object, scope)` to ensure declined proposals are never re-proposed.

---

### 3.3. Retrieval & GraphRAG Subsystem

The retrieval pipeline executes hybrid seed discovery, cycle-safe graph expansion, and multi-factor reranking in sub-50ms latency.

```mermaid
flowchart LR
    Query([Natural Language Query]) --> Parse[query.py: Deterministic Parser]
    Parse --> Hybrid[hybrid_search.py: Parallel Discovery]
    
    subgraph ParallelSearch ["Parallel Seed Search"]
        Hybrid --> Vector[Neo4j 384-dim Vector Search]
        Hybrid --> BM25[Neo4j Lucene Fulltext Search]
    end
    
    Vector --> RRF[rrf.py: Reciprocal Rank Fusion]
    BM25 --> RRF
    RRF -->|0 Seeds?| Fallback[Semantic Vector Seed Fallback]
    Fallback --> TopSeeds[Top-k Seed Entities]
    RRF -->|Seeds Found| TopSeeds
    
    TopSeeds --> Traverse[traversal.py: Cycle-Safe 1-2 Hop Traversal]
    Traverse --> CandidatePaths[Candidate Paths & Edges]
    CandidatePaths --> Rerank[ranking.py: Composite Cross-Encoder Scoring]
    Rerank --> Formatter[memory_context.py: Canonical Prompt Block]
    Formatter --> ContextOut([Attributed Memory Context + Citations])
```

#### Core Components
1. **[`QueryParser`](../kryptodb/core/retrieval/query.py)**: Deterministic, sub-millisecond query parsing extracting cleaned tokens, quoted terms, and temporal keywords (`"previously"`, `"history"`, `"before"`).
2. **[`HybridSearchEngine`](../kryptodb/core/retrieval/hybrid_search.py)**:
   - Queries `entity_embedding_idx` (dense cosine similarity).
   - Queries `entity_name_ft` (Lucene BM25).
   - Fuses rankings using [`reciprocal_rank_fusion`](../kryptodb/core/retrieval/rrf.py):
     $$\text{RRF}(d) = \sum_{m \in \{\text{vector}, \text{bm25}\}} \frac{1}{60 + \text{rank}_m(d)}$$
   - **Semantic Seed Fallback**: When queries have zero lexical overlap with entity names (e.g. associative questions), it falls back to cosine similarity over entity and relationship embeddings in the active scope.
3. **[`MultiHopTraverser`](../kryptodb/core/retrieval/traversal.py)**:
   - **1-Hop Expansion**: Discovers direct incoming and outgoing facts.
   - **2-Hop Associative Expansion**: Traverses through intermediate nodes with strict cycle suppression:
     $$s \ne t \land s \ne \text{mid} \land \text{mid} \ne t \land e_1 \ne e_2$$
   - **Hub Suppression**: Automatically prunes high-degree hub nodes ($\text{degree} > 50$) to avoid context dilution from dense distractor entities.
4. **[`PathReranker`](../kryptodb/core/retrieval/ranking.py)**: Combines multiple signals into a normalized score:
   $$\text{FinalScore}(P) = w_{\text{rel}} \cdot S_{\text{cross\_encoder}} + w_{\text{conf}} \cdot \overline{C}(P) + w_{\text{rec}} \cdot \text{Recency}(P) - \lambda_{\text{hop}} \cdot (\text{hops} - 1)$$
   Candidates scoring below `recall_relevance_cutoff` ($0.20$) are pruned.
5. **[`MemoryContextBuilder`](../kryptodb/core/retrieval/memory_context.py)**: Constructs structured `<retrieved_memories>` prompt injection blocks with standardized citations (`[Scope: ..., Edge: ...]`), preventing LLMs from confusing stored facts with immediate user statements.

---

### 3.4. Infrastructure & Data Topology

#### Neo4j Graph Model
- **`:Entity` Nodes**: Represent real-world entities (people, projects, databases, environments).
  - Properties: `id`, `name`, `norm_name` (NFKC casefold canonical identifier), `tenant_id`, `embedding` (384-dim vector), `created_at`, `updated_at`.
- **`[:FACT]` Relationships**: Directed semantic facts connecting entities `(s:Entity)-[:FACT]->(o:Entity)`.
  - Properties: `id`, `predicate`, `description`, `confidence`, `trust_weight`, `scope`, `tenant_id`, `user_id`, `status` (`active` | `superseded` | `revoked`), `version`, `previous_version_id`, `superseded_by`, `valid_from`, `valid_until`, `created_at`, `source_agent_id`, `idempotency_key`.
- **`:Event` Nodes**: Episodic conversation turns.
- **`:Episode` Nodes**: Consolidated multi-turn conversation summaries.

#### Native Indexes & Constraints in Neo4j
- **Vector Indexes**:
  - `entity_embedding_idx`: 384-dim Cosine index on `(:Entity).embedding`
  - `fact_embedding_idx`: 384-dim Cosine index on `[:FACT].embedding`
- **Fulltext Lucene Indexes**:
  - `entity_name_ft`: Fulltext index on `(:Entity).name`
  - `fact_text_ft`: Fulltext index on `[:FACT].description`
- **Uniqueness & Lookup Constraints**:
  - `entity_tenant_norm_name_unique`: Unique `(tenant_id, norm_name)` on `:Entity`
  - `constraint_entity_name_tenant`: Unique `(name, tenant_id)` on `:Entity`
  - `constraint_fact_id_tenant`: Unique `(id, tenant_id)` on `[:FACT]`
  - `index_entity_tenant`: B-tree index on `(:Entity).tenant_id`
  - `index_fact_tenant_status`: Composite index on `[:FACT].(tenant_id, status)`

#### Concurrency & Write Locking
All fact creations in `WRITE_FACT_QUERY` acquire a transactional write lock on the subject entity node (`SET s._write_lock = true ... REMOVE s._write_lock`). This serializes concurrent writes for `Cardinality.ONE` relationships, completely preventing race conditions and duplicate first writes across parallel agents.

#### Centralized Queries Module
All Cypher interactions are centralized in [`kryptodb/infrastructure/neo4j/queries.py`](../kryptodb/infrastructure/neo4j/queries.py). Domain modules never execute inline or ad-hoc Cypher strings.

#### Audit Trail & Hash-Chained Ledger
Every mutation (memory write, correction, revocation, session activation, and admin action) is committed to an append-only, tamper-evident SQLite hash chain managed by [`AuditLedger`](../kryptodb/infrastructure/audit_ledger.py) stored at `data/audit.db`.

---

### 3.5. Agent Runtime & HITL State Machine

The agent runtime ([`kryptodb/agent_runtime/langgraph/graph.py`](../kryptodb/agent_runtime/langgraph/graph.py)) is implemented as a compiled LangGraph state machine.

```mermaid
stateDiagram-v2
    [*] --> intent_classifier
    
    intent_classifier --> recall_node: Question / Inquiry present
    intent_classifier --> extraction_node: Statement / Fact present (no inquiry)
    
    recall_node --> tools_query_memory: Query tools
    tools_query_memory --> recall_eval: Evaluate relevance
    recall_eval --> reasoning_node: Synthesize response
    
    reasoning_node --> extraction_node: Statement present in mixed turn
    reasoning_node --> [*]: Pure inquiry completed
    
    extraction_node --> conflict_resolution: Extract triples
    conflict_resolution --> direct_write_node: Non-sensitive scope
    conflict_resolution --> hitl_interrupt: Sensitive scope (CONFIDENTIAL / RESTRICTED)
    
    hitl_interrupt --> direct_write_node: Approved by reviewer (/chat/{id}/approve)
    hitl_interrupt --> rejection_node: Rejected by reviewer (/chat/{id}/reject)
    
    direct_write_node --> [*]: Write committed & event logged
    rejection_node --> [*]: Rejection recorded in RejectionStore
```

#### Clean Output Channel Separation
To prevent output stack contamination (DEF-02):
- Human-facing agent reasoning is strictly preserved in `state.messages[-1]`.
- Internal memory write notifications (`"Fact committed: ..."`) are published exclusively to `state.system_events` and WebSocket event streams, never clobbering user conversation turns.

---

### 3.6. Next.js WebGL Frontend (`ui/`)

The frontend application provides real-time visualization and administrative governance:
- **Graph Explorer ([`GraphExplorer.tsx`](../ui/src/app/GraphExplorer.tsx))**: Sigma.js WebGL canvas utilizing ForceAtlas2 physics layout, color-coded by tenant and scope, with animated particle pulses along active multi-hop retrieval paths.
- **3D Earth Graph ([`earth-graph.tsx`](../ui/src/components/earth-graph.tsx))**: Global orbital graph view mapping multi-region cloud deployment nodes and cross-tenant bridges.
- **Interactive Chat Popup ([`ChatPopup.tsx`](../ui/src/app/ChatPopup.tsx))**: Real-time streaming chat interface with interactive memory cards:
  - Yellow cards for pending HITL writes with one-click Approve/Reject buttons.
  - Green badges showing committed `(Subject, Predicate, Object)` triples.
  - Interactive citation tags linking assistant answers directly to graph edges.


## Current Capabilities & Known Limitations

- **Storage Modes (`KRYPTODB_STORAGE_MODE`):** Defaults to `plaintext` (logical isolation via `RequestContext`, `PolicyEngine`, and `FilterBuilder` in Neo4j Community Edition `5.21.2-community`). Setting `KRYPTODB_STORAGE_MODE=encrypted` enables v3 daemon-side AES-256-GCM envelope encryption, keyed HMAC blind indexes, and `RAMVectorIndex` ([`docs/audit/ENCRYPTION_PLAN.md`](audit/ENCRYPTION_PLAN.md)).
- **Unified Access Control:** HTTP REST, WebSocket, FastMCP, and LangGraph tools authenticate through `Authenticator` (SQLite SHA-256 hashed keys, zero default dev keys) and enforce tenant, role, and scope boundaries via [`kryptodb/core/identity/policy.py`](../kryptodb/core/identity/policy.py) (`PolicyEngine`).
- **Bi-Temporal Queries:** `recorded_from` / `recorded_to` timestamps are recorded on writes, while `as_of_valid` / `as_of_recorded` historical query parameters in `FilterBuilder` support temporal filtering.
- **Legacy Stack Removed:** The unmounted v0.1.0 stack (`daemon/server.py`, `daemon/mcp_server.py`, `graph/`, `memory_api/`, `agent/`, `integrity/`, `legacy/`) has been deleted.
