'use client'
import AgentActivityModal from '../ChatPopup'

import Link from 'next/link'
import { useCallback, useEffect, useState } from 'react'
import {
    Activity, AlertCircle, Bot, Check, ChevronRight, Clipboard, GitBranch, KeyRound, Layers,
    Menu, Network, Play, Plus, RefreshCw, Search, Shield, Sparkles, Trash2, X,
} from 'lucide-react'
import {
    apiFetch, errorDetail, getApiKey, normalizeAgents, postJson, setActiveAgent, setApiKey as saveApiKey,
    type BackendAgent, type GraphNode, type Selection,
} from '@/lib/api'
import type { TraversalStep } from '../GraphExplorer'

type View = 'Graph Explorer' | 'Agents & Keys' | 'Audit Log'

const nav: { label: View; icon: typeof Network }[] = [
    { label: 'Graph Explorer', icon: Network },
    { label: 'Agents & Keys', icon: Bot },
    { label: 'Audit Log', icon: Activity },
]

function StatusDot({ status = 'active' }: { status?: string }) { return <span className={`status-dot ${status}`} aria-label={status} /> }
function Kbd({ children }: { children: React.ReactNode }) { return <span className="kbd">{children}</span> }
function ScopeChip({ name }: { name: string }) { return <span className={`scope-chip scope-${name.toLowerCase().replace(/[^a-z]/g, '-')}`}><span className="scope-mark" />{name}</span> }
function Button({ children, className = '', onClick, title, style, disabled }: { children: React.ReactNode; className?: string; onClick?: () => void; title?: string; style?: React.CSSProperties; disabled?: boolean }) { 
    return <button title={title} onClick={onClick} style={style} disabled={disabled} className={`ui-button ${className}`}>{children}</button> 
}

import dynamic from 'next/dynamic'
const LiveGraph = dynamic(() => import('../GraphExplorer'), { ssr: false })

type ProvenanceStep = {
    hop: number
    source: string
    predicate: string
    target: string
    edge_id: string
    scope: string
    confidence: number
    status: string
}

type ApiKeyRecord = { key_id: string; agent_id: string; role?: string; status?: string; scopes?: string[] }

type AuditEvent = { seq?: number; timestamp?: string; actor?: string; action?: string; scope?: string; outcome?: string }

type SearchResult = {
    fact_id: string
    summary: string
    hops: number
    final_score: number
    relevance_score: number
    confidence: number
    recency_score: number
    citation_tag: string
    provenance_path: ProvenanceStep[]
}

type PredicateDef = {
    name: string
    cardinality: 'ONE' | 'MANY'
    description: string
}

/* ========================================================================= */
/* Inspector Component                                                      */
/* ========================================================================= */
function Inspector({ node, onClose, onRevokeFact }: { node: Selection | null; onClose: () => void; onRevokeFact: (fact: Extract<Selection, { type: 'fact' }>) => void }) {
    if (!node) return null;

    const fact = node.type === 'fact' ? node : null
    const title = node.type === 'fact' ? `${node.sourceName} ${node.predicate} ${node.targetName}` : node.name || node.id

    return (
        <aside className="inspector">
            <div className="inspector-head">
                <div>
                    <span className="eyebrow">{fact ? 'Fact inspector' : 'Node inspector'}</span>
                    <h2>{title}</h2>
                </div>
                <Button title="Close inspector" onClick={onClose}><X size={15} /></Button>
            </div>

            <div className="inspector-state">
                <Network size={16} />
                <div>
                    <strong>{node.type === 'fact' ? 'Attributed Graph Fact' : (node.embedding_status?.includes('Encrypted') ? 'Encrypted Entity' : 'Entity Node')}</strong>
                    <span>{node.type === 'fact' ? `Traversable in Cypher 2-Hop Engine` : (node.embedding_status || 'Vector Indexed (384-dim Cosine)')}</span>
                </div>
            </div>

            <div className="field-list">
                <div><span>{fact ? 'fact_id' : 'node_id'}</span><code>{node.id}</code></div>
                {node.tenant_id && <div><span>tenant_id</span><code>{node.tenant_id}</code></div>}
                {node.type === 'fact' ? (
                    <>
                        <div><span>status</span><code style={{ color: node.status === 'active' ? 'var(--accent)' : '#f59e0b' }}>{node.status || 'active'}</code></div>
                        {node.confidence !== undefined && <div><span>confidence</span><code>{Math.round(node.confidence * 100)}%</code></div>}
                        <div><span>scope</span><ScopeChip name={node.scope} /></div>
                        {node.valid_from && <div><span>validity</span><code>{`${node.valid_from.slice(0, 10)} → ${node.valid_until ? node.valid_until.slice(0, 10) : '∞'}`}</code></div>}
                    </>
                ) : (
                    <>
                        <div><span>kind</span><code>{node.kind || 'Entity'}</code></div>
                        {node.embedding_status && <div><span>embeddings</span><code>{node.embedding_status}</code></div>}
                    </>
                )}
            </div>

            {fact && fact.status === 'active' && (
                <div style={{ padding: '12px 16px' }}>
                    <Button 
                        onClick={() => onRevokeFact(fact)}
                        className="primary" 
                        style={{ width: '100%', background: '#ef4444', borderColor: '#ef4444' }}
                    >
                        <Trash2 size={13} /> Revoke Fact
                    </Button>
                </div>
            )}

            <div className="inspector-section">
                <span className="eyebrow">Properties</span>
                {Object.entries(node)
                    .filter(([k, v]) => v != null && !['type', 'label', 'color', 'size'].includes(k))
                    .map(([k, v]) => (
                        <div className="edge-row" key={k}>
                            <GitBranch size={14} />
                            <code>{k}: {String(v)}</code>
                        </div>
                    ))}
            </div>
        </aside>
    )
}

/* ========================================================================= */
/* Propose Fact Modal                                                       */
/* ========================================================================= */
function ProposeFactModal({
    isOpen,
    onClose,
    predicates,
    onFactProposed
}: {
    isOpen: boolean
    onClose: () => void
    predicates: PredicateDef[]
    onFactProposed: () => void
}) {
    const [subject, setSubject] = useState('')
    const [predicate, setPredicate] = useState('WORKS_FOR')
    const [object, setObject] = useState('')
    const [scope, setScope] = useState('default')
    const [confidence, setConfidence] = useState(1.0)
    const [description, setDescription] = useState('')
    const [loading, setLoading] = useState(false)
    const [error, setError] = useState('')

    if (!isOpen) return null

    const selectedPred = predicates.find(p => p.name === predicate)
    const isOne = selectedPred?.cardinality === 'ONE'

    const handleSubmit = async (e: React.FormEvent) => {
        e.preventDefault()
        if (!subject.trim() || !object.trim() || !predicate.trim()) {
            setError('Subject, Predicate, and Object are required.')
            return
        }

        setLoading(true)
        setError('')
        try {
            const res = await postJson('/api/v1/memory/write', {
                subject: subject.trim(),
                predicate: predicate.trim(),
                object: object.trim(),
                scope: scope.trim() || 'default',
                confidence: Number(confidence),
                description: description.trim() || undefined
            })
            if (!res.ok) throw new Error(await errorDetail(res))

            onFactProposed()
            onClose()
            setSubject('')
            setObject('')
            setDescription('')
        } catch (err) {
            setError(err instanceof Error ? err.message : 'An error occurred')
        } finally {
            setLoading(false)
        }
    }

    return (
        <div className="propose-modal-backdrop" onClick={onClose}>
            <div className="propose-modal" onClick={e => e.stopPropagation()}>
                <div className="propose-modal-head">
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <Sparkles size={17} style={{ color: 'var(--accent)' }} />
                        <strong>Propose Memory Fact</strong>
                    </div>
                    <Button onClick={onClose}><X size={15} /></Button>
                </div>

                <form onSubmit={handleSubmit} className="propose-modal-body">
                    {error && <div style={{ color: '#ef4444', fontSize: '12px' }}>{error}</div>}

                    <div className="propose-form-row">
                        <label>Subject (Source Entity)</label>
                        <input 
                            placeholder="e.g. Alice, Production Cluster" 
                            value={subject} 
                            onChange={e => setSubject(e.target.value)} 
                            required 
                        />
                    </div>

                    <div className="propose-form-row">
                        <label>Predicate (Relation)</label>
                        <select 
                            value={predicate} 
                            onChange={e => setPredicate(e.target.value)}
                        >
                            {predicates.map(p => (
                                <option key={p.name} value={p.name}>
                                    {p.name} ({p.cardinality})
                                </option>
                            ))}
                        </select>
                    </div>

                    {isOne && (
                        <div className="conflict-warning-alert">
                            <AlertCircle size={16} style={{ flexShrink: 0, marginTop: 1 }} />
                            <div>
                                <strong>Functional Predicate (Cardinality.ONE):</strong>
                                <br />
                                If an active fact for <code>({subject || 'Subject'} -[{predicate}]-&gt; ...)</code> already exists, writing a higher confidence fact will supersede the prior fact.
                            </div>
                        </div>
                    )}

                    <div className="propose-form-row">
                        <label>Object (Target Entity)</label>
                        <input 
                            placeholder="e.g. Bob, Database X" 
                            value={object} 
                            onChange={e => setObject(e.target.value)} 
                            required 
                        />
                    </div>

                    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
                        <div className="propose-form-row">
                            <label>Scope</label>
                            <input 
                                placeholder="default, research, engineering" 
                                value={scope} 
                                onChange={e => setScope(e.target.value)} 
                            />
                        </div>
                        <div className="propose-form-row">
                            <label>Confidence: {Math.round(confidence * 100)}%</label>
                            <input 
                                type="range" 
                                min="0.1" 
                                max="1.0" 
                                step="0.05" 
                                value={confidence} 
                                onChange={e => setConfidence(parseFloat(e.target.value))} 
                            />
                        </div>
                    </div>

                    <div className="propose-form-row">
                        <label>Description / Context (Optional)</label>
                        <input 
                            placeholder="Context sentence or extraction quote" 
                            value={description} 
                            onChange={e => setDescription(e.target.value)} 
                        />
                    </div>

                    <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 10 }}>
                        <Button onClick={onClose}>Cancel</Button>
                        <Button className="primary" disabled={loading}>
                            {loading ? 'Evaluating...' : 'Propose Fact ⚡'}
                        </Button>
                    </div>
                </form>
            </div>
        </div>
    )
}

/* ========================================================================= */
/* GraphExplorer with Hybrid Search & Provenance Drawer                      */
/* ========================================================================= */
async function searchMemory(query: string, maxHops: number, topK: number): Promise<{ results: SearchResult[]; latency: number }> {
    const startedAt = performance.now()
    const res = await postJson('/api/v1/memory/search', { query, max_hops: maxHops, top_k: topK })
    if (!res.ok) throw new Error(await errorDetail(res))
    const results: SearchResult[] = await res.json()
    return { results, latency: Math.round(performance.now() - startedAt) }
}

function GraphExplorer({ selected, onSelect, storageMode }: { selected: Selection | null; onSelect: (selection: Selection | null) => void; storageMode?: string }) {
    const [searchQuery, setSearchQuery] = useState('')
    const [maxHops, setMaxHops] = useState(2)
    const [topK, setTopK] = useState(5)
    const [searching, setSearching] = useState(false)
    const [searchResults, setSearchResults] = useState<SearchResult[]>([])
    const [activeResultIdx, setActiveResultIdx] = useState<number | null>(null)
    const [activeTraversal, setActiveTraversal] = useState<TraversalStep[]>([])
    const [refreshKey, setRefreshKey] = useState(0)
    const [predicates, setPredicates] = useState<PredicateDef[]>([])
    const [proposeOpen, setProposeOpen] = useState(false)
    const [notice, setNotice] = useState<{ text: string; failed?: boolean } | null>(null)
    const showNotice = (text: string, failed = false) => {
        setNotice({ text, failed })
        setTimeout(() => setNotice(null), failed ? 6000 : 3000)
    }
    const [lastLatency, setLastLatency] = useState<number | null>(null)

    useEffect(() => {
        apiFetch('/ontology')
            .then(res => res.ok ? res.json() : { predicates: [] })
            .then(data => {
                if (data.predicates) setPredicates(data.predicates)
            })
            .catch(() => {})
    }, [])

    const handleSearch = async (e?: React.FormEvent) => {
        e?.preventDefault()
        if (!searchQuery.trim()) return

        setSearching(true)
        try {
            const { results, latency } = await searchMemory(searchQuery.trim(), maxHops, topK)
            setLastLatency(latency)
            setSearchResults(results)
            if (results.length > 0) selectResult(0, results)
            else showNotice('No matching facts found.')
        } catch (err) {
            setSearchResults([])
            showNotice(`Search failed: ${(err as Error).message}`, true)
        } finally {
            setSearching(false)
        }
    }

    const selectResult = (index: number, results = searchResults) => {
        setActiveResultIdx(index)
        const res = results[index]
        if (!res) return

        setActiveTraversal(res.provenance_path.map(step => ({ edgeId: step.edge_id })))

        const last = res.provenance_path.at(-1)
        if (last) {
            onSelect({
                type: 'fact', id: last.edge_id, sourceName: last.source, targetName: last.target,
                predicate: last.predicate, scope: last.scope, confidence: last.confidence, status: last.status,
            })
        }
    }

    const handleRevoke = async (fact: Extract<Selection, { type: 'fact' }>) => {
        try {
            const res = await apiFetch(`/api/v1/memory/revoke/${encodeURIComponent(fact.id)}`, {
                method: 'DELETE',
                // Admins see every tenant; the API ignores this header for other keys
                headers: fact.tenant_id ? { 'X-Tenant-ID': fact.tenant_id } : undefined,
            })
            if (!res.ok) throw new Error(await errorDetail(res))
            showNotice(`Revoked: ${fact.sourceName} ${fact.predicate} ${fact.targetName}`)
            setSearchResults(prev => prev.filter(r => !r.provenance_path.some(step => step.edge_id === fact.id)))
            setActiveResultIdx(null)
            setRefreshKey(k => k + 1)
            onSelect(null)
        } catch (err) {
            showNotice(`Not revoked: ${(err as Error).message}`, true)
        }
    }

    return (
        <section className="view-content graph-view" style={{ position: 'relative' }}>
            {/* Top Search & Actions Bar */}
            <div className="graph-search-container">
                <form onSubmit={handleSearch} className="graph-search-input-wrap">
                    <Search size={15} style={{ color: '#64748b' }} />
                    <input 
                        value={searchQuery}
                        onChange={e => setSearchQuery(e.target.value)}
                        placeholder="Ask anything across agent memory (e.g., 'Who does Alice manage?')..."
                        aria-label="Query memory graph"
                    />
                </form>

                <div className="graph-search-controls">
                    <select 
                        value={maxHops} 
                        onChange={e => setMaxHops(Number(e.target.value))}
                        title="Maximum Cypher traversal depth"
                    >
                        <option value={1}>1 Hop</option>
                        <option value={2}>2 Hops</option>
                    </select>

                    <select 
                        value={topK} 
                        onChange={e => setTopK(Number(e.target.value))}
                        title="Top K results"
                    >
                        <option value={5}>Top 5</option>
                        <option value={10}>Top 10</option>
                        <option value={20}>Top 20</option>
                    </select>

                    <Button onClick={() => handleSearch()} className="primary" disabled={searching}>
                        {searching ? <RefreshCw size={13} className="rotate" /> : <Play size={13} />} Run Query ⚡
                    </Button>

                    <Button onClick={() => setProposeOpen(true)}>
                        <Plus size={14} /> Propose Fact
                    </Button>
                </div>
            </div>

            <div className="stats-strip">
                <div><span>Hop Bound</span><strong style={{ fontVariantNumeric: 'tabular-nums' }}>{maxHops} Hop{maxHops > 1 ? 's' : ''} (Cycle-Free)</strong></div>
                <div><span>Index Strategy</span><strong style={{ fontVariantNumeric: 'tabular-nums' }}>{storageMode === 'encrypted' ? 'Encrypted RAMVector + RRF' : 'Hybrid RRF (Dense + BM25)'}</strong></div>
                <div><span>Search Latency</span><strong style={{ fontVariantNumeric: 'tabular-nums' }}>{lastLatency !== null ? `${lastLatency}` : '--'}<span className="unit">ms</span></strong></div>
                <div className="stats-status"><StatusDot status={storageMode ? 'active' : 'revoked'} /> <span>{storageMode === 'encrypted' ? 'Encrypted Graph Ready' : storageMode ? 'Plaintext Graph Ready' : 'Backend Offline'}</span></div>
            </div>

            {notice && (
                <div style={{ position: 'absolute', top: 90, left: 20, zIndex: 30, background: notice.failed ? '#B42318' : '#1E7A56', color: '#fff', padding: '6px 14px', borderRadius: 8, boxShadow: '0 2px 8px rgba(22, 24, 29, 0.12)', fontSize: 12 }} role="status">
                    {notice.text}
                </div>
            )}

            <div className="graph-layout">
                <LiveGraph 
                    selected={selected} 
                    onSelect={onSelect} 
                    activeTraversal={activeTraversal}
                    refreshKey={refreshKey}
                />
                <Inspector 
                    node={selected} 
                    onClose={() => onSelect(null)} 
                    onRevokeFact={handleRevoke}
                />
            </div>

            {/* Attribution Results Drawer */}
            {searchResults.length > 0 && (
                <div className="attribution-results-drawer">
                    <div className="attribution-drawer-head">
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                            <Layers size={14} style={{ color: 'var(--accent)' }} />
                            <span>Retrieved <strong>{searchResults.length}</strong> Attributed Results via Hybrid RRF + 2-Hop Traversal</span>
                        </div>
                        <Button onClick={() => setSearchResults([])}><X size={13} /></Button>
                    </div>

                    <div className="attribution-drawer-body">
                        {searchResults.map((res, idx) => (
                            <div 
                                key={res.fact_id + idx}
                                className={`attribution-card ${activeResultIdx === idx ? 'active' : ''}`}
                                onClick={() => selectResult(idx)}
                            >
                                <div className="attribution-card-top">
                                    <span className="attribution-summary">{res.summary}</span>
                                    <div className="attribution-pills">
                                        <span className="score-pill">Score: {(res.final_score * 100).toFixed(1)}%</span>
                                        <span className="score-pill secondary">{res.hops} Hop{res.hops > 1 ? 's' : ''}</span>
                                        <span className="score-pill secondary">Rel: {res.relevance_score.toFixed(2)}</span>
                                        <span className="score-pill secondary">Conf: {Math.round(res.confidence * 100)}%</span>
                                    </div>
                                </div>

                                <div className="provenance-path-flow">
                                    <span>Path:</span>
                                    {res.provenance_path.map((p, pIdx) => (
                                        <span key={p.edge_id + pIdx} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                                            <code>{p.source}</code>
                                            <span className="provenance-arrow">-[{p.predicate}]-&gt;</span>
                                            <code>{p.target}</code>
                                        </span>
                                    ))}
                                    <span style={{ marginLeft: 'auto', color: '#64748b', fontSize: 10 }}>{res.citation_tag}</span>
                                </div>
                            </div>
                        ))}
                    </div>
                </div>
            )}

            <ProposeFactModal 
                isOpen={proposeOpen}
                onClose={() => setProposeOpen(false)}
                predicates={predicates}
                onFactProposed={() => {
                    showNotice('Fact saved.')
                    setRefreshKey(k => k + 1)
                }}
            />
        </section>
    )
}

/* ========================================================================= */
/* AgentsView Component (Pruned of Legacy Crypto & Scope Keys)               */
/* ========================================================================= */
function AgentsView() {
    const [agents, setAgents] = useState<BackendAgent[]>([])
    const [keys, setKeys] = useState<ApiKeyRecord[]>([])
    const [apiKey, setApiKey] = useState(getApiKey)
    const [agentId, setAgentId] = useState('')
    const [scopes, setScopes] = useState('')
    const [keyRole, setKeyRole] = useState<'reader' | 'writer' | 'admin'>('writer')
    const [keyTenantId, setKeyTenantId] = useState('default')
    const [notice, setNotice] = useState('')

    const load = useCallback(() => Promise.all([
        apiFetch('/agents').then(r => r.ok ? r.json() : Promise.reject(new Error('Admin API key required'))),
        apiFetch('/admin/api-keys').then(r => r.ok ? r.json() : { keys: [] }),
    ]).then(([agentData, keyData]) => {
        setAgents(normalizeAgents(agentData))
        setKeys(keyData.keys || [])
    }).catch((e: Error) => setNotice(e.message)), [])

    useEffect(() => { void load() }, [load])

    const saveKey = () => {
        saveApiKey(apiKey.trim())
        setNotice('Credential saved in this browser.')
        load()
    }

    const scopeList = () => scopes.split(',').map(s => s.trim()).filter(Boolean)

    const selectAgent = (id: string) => {
        const a = agents.find(item => item.id === id)
        setAgentId(id)
        if (!a) return // still typing, or a new agent
        setScopes(a.allowed_scopes.join(', '))
        if (a.tenant_id) setKeyTenantId(a.tenant_id)
        setActiveAgent(id)
    }

    const updateScopes = async () => {
        if (!agentId.trim()) { setNotice('Please enter or select an Agent ID first.'); return }
        const r = await postJson('/admin/agents', { agent_id: agentId.trim(), scopes: scopeList(), tenant_id: keyTenantId.trim() || 'default' })
        setNotice(r.ok ? `Scopes updated for ${agentId.trim()}.` : 'Could not update scopes.')
        load()
    }

    const createKey = async () => {
        if (!agentId.trim()) { setNotice('Please enter or select an Agent ID first.'); return }
        const r = await postJson('/admin/api-keys', { agent_id: agentId.trim(), tenant_id: keyTenantId.trim() || 'default', role: keyRole, scopes: scopeList() })
        const data = await r.json()
        setNotice(r.ok ? `New API Key issued: ${data.api_key}` : (data.detail || 'Could not create key.'))
        load()
    }

    const [copiedId, setCopiedId] = useState<string | null>(null)

    const copyMcpConfig = (targetAgent: string) => {
        const cfg = JSON.stringify({
            mcpServers: {
                kryptodb: {
                    command: 'uv',
                    args: ['run', '--directory', '/absolute/path/to/KryptoDB', 'python', '-m', 'kryptodb.interfaces.mcp.server'],
                    env: { KRYPTODB_API_KEY: `<API key issued to ${targetAgent || 'your-agent'}>` },
                },
            },
        }, null, 2)
        navigator.clipboard?.writeText(cfg)
        setCopiedId(targetAgent)
        setTimeout(() => setCopiedId(null), 1500)
    }

    const revokeKey = async (id: string) => {
        const r = await apiFetch(`/admin/api-keys/${id}/revoke`, { method: 'POST' })
        setNotice(r.ok ? `Revoked ${id}.` : 'Could not revoke key.')
        load()
    }

    return (
        <section className="view-content" style={{ maxWidth: 880, margin: 0 }}>
            <ViewTitle title="Agents & Keys" subtitle="Manage agent identities, scopes, API keys, and MCP client configs." />

            {/* Live Agents Grid */}
            <div className="live-agents-panel">
                <div className="live-agents-heading">
                    <div>
                        <span className="eyebrow">Agent Identities</span>
                        <h2>{agents.length} Registered System Agents</h2>
                    </div>
                    <span className="live-agents-state"><StatusDot status={agents.length > 0 ? 'active' : 'pending'} /> {agents.length > 0 ? 'Authenticated' : 'Admin key required'}</span>
                </div>
                <div className="live-agents-grid">
                    {agents.map(agent => (
                        <button 
                            key={agent.id} 
                            className={`live-agent-card ${agentId === agent.id ? 'selected' : ''}`} 
                            onClick={() => selectAgent(agent.id)}
                        >
                            <span className="avatar">{agent.initials}</span>
                            <span className="live-agent-copy">
                                <strong>{agent.id}</strong>
                                <small>{agent.allowed_scopes?.length || 0} scope{agent.allowed_scopes?.length === 1 ? '' : 's'}</small>
                            </span>
                            <span className="live-agent-check"><StatusDot /></span>
                        </button>
                    ))}
                </div>
            </div>

            {/* Admin Connection */}
            <div className="panel setup-panel" style={{ marginBottom: 16 }}>
                <span className="eyebrow">Administrator Credential</span>
                <p className="mono-muted">Enter the master admin key to manage agent scopes and issue new API credentials.</p>
                <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
                    <input 
                        type="password" 
                        value={apiKey} 
                        onChange={e => setApiKey(e.target.value)} 
                        placeholder="Paste KRYPTODB_ADMIN_API_KEY (e.g. kdb-admin-...)" 
                        aria-label="Administrator API key" 
                        style={{ flex: 1 }} 
                    />
                    <Button onClick={saveKey} className="primary">Connect Admin</Button>
                </div>
                {notice && <p className="mono-muted" style={{ marginTop: 10, color: 'var(--accent)' }}>{notice}</p>}
            </div>

            {/* Manage Permissions & Credentials */}
            <div className="panel setup-panel" style={{ marginBottom: 16 }}>
                <span className="eyebrow">Permissions & API Keys</span>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 14, marginTop: 12 }}>
                    <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
                        <label style={{ minWidth: 120, whiteSpace: 'nowrap' }} htmlFor="agent-id">Agent:</label>
                        <input
                            id="agent-id"
                            list="known-agents"
                            value={agentId}
                            onChange={e => selectAgent(e.target.value)}
                            placeholder="Choose an agent, or type a new name"
                            style={{ flex: 1 }}
                        />
                        <datalist id="known-agents">
                            {agents.map(a => <option key={a.id} value={a.id}>{a.allowed_scopes.join(', ')}</option>)}
                        </datalist>
                    </div>

                    <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
                        <label style={{ minWidth: 120, whiteSpace: 'nowrap' }}>Allowed Scopes:</label>
                        <input 
                            value={scopes} 
                            onChange={e => setScopes(e.target.value)} 
                            placeholder="default, research, engineering" 
                            style={{ flex: 1 }} 
                        />
                    </div>

                    <div style={{ display: 'flex', gap: 12, alignItems: 'center' }}>
                        <label style={{ minWidth: 120, whiteSpace: 'nowrap' }}>Role &amp; Tenant:</label>
                        <select
                            value={keyRole}
                            onChange={e => setKeyRole(e.target.value as 'reader' | 'writer' | 'admin')}
                            style={{ padding: '8px 12px', background: 'var(--card)', border: '1px solid var(--border)', borderRadius: '8px', boxShadow: '0 1px 3px rgba(22, 24, 29, 0.06)', color: 'var(--ink)' }}
                        >
                            <option value="reader">reader (read-only)</option>
                            <option value="writer">writer (read/write/revoke)</option>
                            <option value="admin">admin (full access)</option>
                        </select>
                        <input
                            value={keyTenantId}
                            onChange={e => setKeyTenantId(e.target.value)}
                            placeholder="tenant_id (default)"
                            style={{ flex: 1 }}
                        />
                    </div>

                    <div style={{ display: 'flex', gap: 8 }}>
                        <Button onClick={updateScopes} className="primary">Save Scopes</Button>
                        <Button onClick={createKey}><KeyRound size={13} /> Issue Agent API Key</Button>
                    </div>

                    {keys.filter(k => !k.status || k.status === 'active').length > 0 && (
                        <div style={{ marginTop: 14 }}>
                            <strong style={{ fontSize: '0.9em' }}>Active Keys ({keys.filter(k => !k.status || k.status === 'active').length}):</strong>
                            <div style={{ display: 'flex', flexDirection: 'column', gap: 6, marginTop: 8, maxHeight: 240, overflowY: 'auto' }}>
                                {keys.filter(k => !k.status || k.status === 'active').map(k => (
                                    <div key={k.key_id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.9em', padding: 8, background: 'var(--surface)', borderRadius: 8, boxShadow: '0 1px 2px rgba(22, 24, 29, 0.05)' }}>
                                        <div>
                                            <code>{k.key_id}</code>
                                            <span style={{ marginLeft: 10, color: 'var(--ink)' }}>Agent: <strong>{k.agent_id || '—'}</strong></span>
                                            {k.role && <span style={{ marginLeft: 8, color: 'var(--accent)', fontSize: '0.85em' }}>[{k.role}]</span>}
                                            <span style={{ marginLeft: 10, color: '#64748b' }}>Scopes: {Array.isArray(k.scopes) ? k.scopes.join(', ') : 'default'}</span>
                                        </div>
                                        <div style={{ display: 'flex', gap: 6 }}>
                                            <Button onClick={() => copyMcpConfig(k.agent_id)} title="Copy MCP config JSON">
                                                {copiedId === k.agent_id ? <Check size={12} /> : <Clipboard size={12} />} {copiedId === k.agent_id ? 'Copied MCP' : 'MCP JSON'}
                                            </Button>
                                            <Button onClick={() => revokeKey(k.key_id)} title="Revoke key"><Trash2 size={12} /></Button>
                                        </div>
                                    </div>
                                ))}
                            </div>
                        </div>
                    )}
                </div>
            </div>
        </section>
    )
}

function ViewTitle({ title, subtitle, action }: { title: string; subtitle: string; action?: React.ReactNode }) { 
    return <div className="view-header compact-header"><div className="title-row"><h1>{title}</h1><span className="divider">/</span><p>{subtitle}</p></div>{action && <div className="header-actions">{action}</div>}</div> 
}

/* ========================================================================= */
/* AuditView (Streamlined Live Hash-Chained Ledger)                          */
/* ========================================================================= */
const AUDIT_ACTION_GROUPS: Record<string, string[]> = {
    write: ['memory:write', 'propose_memory', 'mcp:propose_memory'],
    revoke: ['memory:revoke', 'mcp:forget_memory', 'forget_encrypted_fact'],
}

function AuditView() {
    const [filter, setFilter] = useState('all')
    const [events, setEvents] = useState<AuditEvent[]>([])
    const [error, setError] = useState('')

    useEffect(() => {
        apiFetch('/audit')
            .then(async res => {
                if (!res.ok) throw new Error(await errorDetail(res))
                setEvents(await res.json())
            })
            .catch((e: Error) => setError(`The audit log could not be loaded: ${e.message}`))
    }, [])

    const filtered = filter === 'all'
        ? events
        : filter === 'denied'
            ? events.filter((e) => (e.outcome || '') === 'denied')
            : events.filter((e) => (AUDIT_ACTION_GROUPS[filter] ?? [filter]).includes(e.action || ''))

    const deniedCount = events.filter((e) => e.outcome === 'denied' || e.outcome === 'blocked').length

    return (
        <section className="view-content">
            <ViewTitle 
                title="Audit Log" 
                subtitle="Live hash-chained policy & memory ledger." 
                action={
                    <div className="filter-row">
                        <select value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Filter audit events">
                            <option value="all">All event types</option>
                            <option value="write">Memory writes</option>
                            <option value="revoke">Memory revocations</option>
                            <option value="create_api_key">API key creation</option>
                            <option value="revoke_api_key">API key revocation</option>
                            <option value="denied">Denied / policy blocks</option>
                        </select>
                    </div>
                } 
            />

            <div className="panel audit-panel">
                <div className="audit-top">
                    <span>HASH-CHAINED AUDIT LEDGER</span>
                    <span><StatusDot status={deniedCount > 0 ? 'pending' : 'active'} /> {filtered.length} entries · {deniedCount} denied</span>
                </div>
                {filtered.map((event, i) => {
                    const outcome = event.outcome || 'allowed'
                    const isDenied = outcome === 'denied' || outcome === 'blocked'
                    return (
                        <div className={`audit-row ${isDenied ? 'blocked' : ''}`} key={event.seq ?? i}>
                            <code className="audit-time">{event.timestamp || ''}</code>
                            <code className="audit-agent">{event.actor || 'system'}</code>
                            <span className={`event-badge ${event.action || ''}`}>{event.action || 'event'}</span>
                            <ScopeChip name={event.scope || 'default'} />
                            <span className="audit-result">
                                {isDenied ? (
                                    <><X size={13} /> denied</>
                                ) : (
                                    <><Check size={13} /> {outcome}</>
                                )}
                            </span>
                        </div>
                    )
                })}
                {filtered.length === 0 && (
                    <div style={{ padding: 20, color: 'var(--muted-foreground)', fontSize: 13 }}>{error || 'No audit events recorded yet.'}</div>
                )}
            </div>
        </section>
    )
}

/* ========================================================================= */
/* CommandPalette                                                           */
/* ========================================================================= */
function CommandPalette({ onClose, onNavigate, onNodeSelect }: { onClose: () => void; onNavigate: (view: View) => void, onNodeSelect: (selection: Selection) => void }) {
    const [query, setQuery] = useState('')
    const [nodes, setNodes] = useState<GraphNode[]>([])

    useEffect(() => {
        apiFetch('/graph/snapshot')
            .then(res => res.ok ? res.json() : { nodes: [] })
            .then(data => setNodes(data.nodes))
            .catch(() => {})
    }, [])

    const baseActions = [
        { icon: Search, name: 'Query memory', subtitle: 'Run GraphRAG hybrid retrieval', shortcut: '↵', action: () => onNavigate('Graph Explorer') },
        { icon: Plus, name: 'Propose fact', subtitle: 'Propose a new memory relation', shortcut: '↵', action: () => onNavigate('Graph Explorer') },
        { icon: Bot, name: 'Jump to Agents & Keys', subtitle: 'Manage identities, scopes, keys & MCP config', shortcut: '↵', action: () => onNavigate('Agents & Keys') },
        { icon: Activity, name: 'Jump to Audit Log', subtitle: 'Hash-chained ledger and policy traces', shortcut: '↵', action: () => onNavigate('Audit Log') }
    ]

    const nodeActions = nodes.map(n => ({
        icon: Network,
        id: n.id,
        name: n.name || n.id,
        subtitle: n.kind || 'Entity',
        shortcut: '↵',
        action: () => {
            onNavigate('Graph Explorer')
            onNodeSelect({ type: 'node', ...n })
        }
    }))

    const actions = [...baseActions.map(a => ({ ...a, id: a.name })), ...nodeActions]
    const shown = actions.filter((a) => `${a.name} ${a.subtitle}`.toLowerCase().includes(query.toLowerCase()))

    return (
        <div className="palette-backdrop" onClick={onClose}>
            <div className="palette" onClick={(e) => e.stopPropagation()}>
                <div className="palette-input">
                    <Search size={18} />
                    <input 
                        autoFocus 
                        value={query} 
                        onChange={(e) => setQuery(e.target.value)} 
                        placeholder="Search entities, predicates, actions..." 
                        onKeyDown={(e) => e.key === 'Escape' && onClose()} 
                    />
                    <Kbd>esc</Kbd>
                </div>
                <div className="palette-label">Actions &amp; Entities</div>
                <div style={{ maxHeight: '300px', overflowY: 'auto' }}>
                    {shown.map((item) => (
                        <button className="palette-item" key={item.id} onClick={() => { item.action(); onClose() }}>
                            <span className="palette-icon"><item.icon size={16} /></span>
                            <span><strong>{item.name}</strong><small>{item.subtitle}</small></span>
                            <Kbd>{item.shortcut}</Kbd>
                            <ChevronRight size={14} />
                        </button>
                    ))}
                    {shown.length === 0 && <div className="no-results">No matches found</div>}
                </div>
                <div className="palette-footer">
                    <span><Kbd>↑↓</Kbd> Navigate</span>
                    <span><Kbd>↵</Kbd> Select</span>
                    <span><Kbd>esc</Kbd> Close</span>
                </div>
            </div>
        </div>
    )
}

/* ========================================================================= */
/* Main Page Shell                                                           */
/* ========================================================================= */
export default function Page() {
    const [view, setView] = useState<View>('Graph Explorer')
    const [palette, setPalette] = useState(false)
    const [mobileNav, setMobileNav] = useState(false)
    const [selectedNode, setSelectedNode] = useState<Selection | null>(null)
    const [activityOpen, setActivityOpen] = useState(false)
    const [healthInfo, setHealthInfo] = useState<{ status?: string; version?: string; storage_mode?: string; plaintext_audit?: { clean?: boolean; violation_count?: number } } | null>(null)
    const [readyInfo, setReadyInfo] = useState<{ status?: string; neo4j?: boolean } | null>(null)

    useEffect(() => {
        apiFetch('/health')
            .then(r => r.ok ? r.json() : null)
            .then(data => { if (data) setHealthInfo(data) })
            .catch(() => setHealthInfo(null))
        apiFetch('/ready')
            .then(r => r.ok ? r.json() : null)
            .then(data => { if (data) setReadyInfo(data) })
            .catch(() => setReadyInfo(null))
    }, [])

    useEffect(() => {
        const handler = (e: KeyboardEvent) => {
            if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
                e.preventDefault()
                setPalette(true)
            }
            if (e.key === 'Escape') setPalette(false)
        }
        window.addEventListener('keydown', handler)
        return () => window.removeEventListener('keydown', handler)
    }, [])

    return (
        <main className="app-shell">

            <aside className={`sidebar ${mobileNav ? 'mobile-open' : ''}`}>
                <div className="brand">
                    <Link href="/" className="brand-link" aria-label="KryptoDB home">
                        <span className="brand-mark" aria-hidden="true">
                            <Network size={16} strokeWidth={1.7} />
                        </span>
                        <span className="brand-wordmark"><em>Krypto</em><strong>DB</strong></span>
                    </Link>
                    <Button className="mobile-close" onClick={() => setMobileNav(false)}><X size={15} /></Button>
                </div>
                <nav>
                    <span className="nav-label">Observe</span>
                    {nav.slice(0, 1).map(({ label, icon: Icon }) => (
                        <button key={label} className={view === label ? 'active' : ''} onClick={() => { setView(label); setMobileNav(false) }}>
                            <Icon size={16} />{label}{view === label && <span className="nav-pulse" />}
                        </button>
                    ))}
                    <span className="nav-label">Govern</span>
                    {nav.slice(1).map(({ label, icon: Icon }) => (
                        <button key={label} className={view === label ? 'active' : ''} onClick={() => { setView(label); setMobileNav(false) }}>
                            <Icon size={16} />{label}{view === label && <span className="nav-pulse" />}
                        </button>
                    ))}
                </nav>
                <div className="sidebar-bottom">
                    <div className="security-note">
                        <Shield size={15} style={{ color: 'var(--accent)' }} />
                        <div>
                            <strong>{healthInfo?.storage_mode === 'encrypted' ? 'Encrypted GraphRAG (v3)' : healthInfo?.storage_mode ? 'Plaintext GraphRAG' : 'Backend Offline'}</strong>
                            <span>
                                {readyInfo?.neo4j ? 'Neo4j Connected' : 'Neo4j Offline'}
                                {healthInfo?.storage_mode === 'encrypted' && healthInfo?.plaintext_audit
                                    ? ` · Audit: ${healthInfo.plaintext_audit.clean ? 'clean' : `${healthInfo.plaintext_audit.violation_count} violations`}`
                                    : ''}
                            </span>
                        </div>
                    </div>
                </div>
            </aside>

            <div className="main-area">
                <header className="topbar">
                    <Button className="menu-button" onClick={() => setMobileNav(true)}><Menu size={17} /></Button>
                    <button className="global-search" onClick={() => setPalette(true)}>
                        <Search size={15} /><span>Search entities, memory, commands…</span><Kbd>⌘ K</Kbd>
                    </button>
                    <div className="top-actions">
                        <div className="stream-status"><StatusDot status={healthInfo?.status === 'ok' ? 'active' : 'revoked'} /> <span>{healthInfo?.status === 'ok' ? 'Live' : 'Offline'}</span></div>
                        <Button
                            title="Agent Activity"
                            onClick={() => setActivityOpen(true)}
                            className={`agent-activity-trigger ${activityOpen ? 'primary' : ''}`}
                        >
                            <Bot size={16} /> Agent Activity
                        </Button>
                    </div>
                </header>

                {view === 'Graph Explorer' && <GraphExplorer selected={selectedNode} onSelect={setSelectedNode} storageMode={healthInfo?.storage_mode} />}
                {view === 'Agents & Keys' && <AgentsView />}
                {view === 'Audit Log' && <AuditView />}
            </div>

            {palette && <CommandPalette onClose={() => setPalette(false)} onNavigate={setView} onNodeSelect={setSelectedNode} />}
            {activityOpen && <AgentActivityModal onClose={() => setActivityOpen(false)} onSelectNode={setSelectedNode} />}
        </main>
    )
}
