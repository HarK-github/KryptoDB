/** The single place the UI reads credentials and talks to the KryptoDB API. */

const API_KEY = 'kryptodb_api_key'
const ACTIVE_AGENT = 'kryptodb_active_agent'
export const API_KEY_CHANGED = 'kryptodb_api_key_changed'
export const ACTIVE_AGENT_CHANGED = 'kryptodb_active_agent_changed'

/** An empty NEXT_PUBLIC_KRYPTODB_URL means the API is served from this page's own origin. */
const API_BASE = process.env.NEXT_PUBLIC_KRYPTODB_URL
    ?? (typeof window !== 'undefined' ? `http://${window.location.hostname}:8000` : 'http://127.0.0.1:8000')

function readStored(name: string): string {
    return typeof window === 'undefined' ? '' : window.localStorage.getItem(name) ?? ''
}

function store(name: string, value: string, event: string) {
    window.localStorage.setItem(name, value)
    window.dispatchEvent(new Event(event))
}

export const getApiKey = () => readStored(API_KEY)
export const setApiKey = (key: string) => store(API_KEY, key, API_KEY_CHANGED)
export const getActiveAgent = () => readStored(ACTIVE_AGENT)
export const setActiveAgent = (agentId: string) => store(ACTIVE_AGENT, agentId, ACTIVE_AGENT_CHANGED)

export function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
    const headers = new Headers(init.headers)
    const apiKey = getApiKey()
    if (apiKey) headers.set('Authorization', `Bearer ${apiKey}`)
    return fetch(`${API_BASE}${path}`, { ...init, headers })
}

export function postJson(path: string, body: unknown): Promise<Response> {
    return apiFetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
}

/** The API's own explanation of a failed request, when it gave one. */
export async function errorDetail(res: Response): Promise<string> {
    const body: unknown = await res.json().catch(() => null)
    const detail = body && typeof body === 'object' && 'detail' in body ? body.detail : null
    return typeof detail === 'string' ? detail : `The request failed (HTTP ${res.status}).`
}

export function chatSocketUrl(threadId: string, apiKey: string): string {
    const base = new URL(API_BASE || window.location.origin)
    base.protocol = base.protocol === 'https:' ? 'wss:' : 'ws:'
    base.pathname = `/chat/${threadId}/stream`
    base.search = new URLSearchParams({ token: apiKey }).toString()
    return base.toString()
}

export type BackendAgent = {
    id: string
    allowed_scopes: string[]
    tenant_id?: string
    initials: string
}

export function normalizeAgents(data: unknown): BackendAgent[] {
    const records: Partial<BackendAgent>[] = Object.values(data ?? {})
    const agents = new Map<string, BackendAgent>()
    for (const record of records) {
        const id = record?.id?.trim()
        if (!id || agents.has(id)) continue
        agents.set(id, {
            id,
            allowed_scopes: (record.allowed_scopes ?? []).filter(Boolean),
            tenant_id: record.tenant_id,
            initials: id.slice(0, 2).toUpperCase(),
        })
    }
    return [...agents.values()]
}

export type GraphNode = {
    id: string
    name?: string | null
    kind?: string
    tenant_id?: string
    embedding_status?: string
}

export type GraphEdge = {
    id: string
    source: string
    target: string
    predicate: string
    description?: string | null
    scope: string
    confidence?: number
    status?: string
    tenant_id?: string | null
    valid_from?: string | null
    valid_until?: string | null
}

/** What the inspector shows. Edges carry entity names for display; their id is the fact id. */
export type Selection =
    | ({ type: 'node' } & GraphNode)
    | ({ type: 'fact'; sourceName: string; targetName: string } & Omit<GraphEdge, 'source' | 'target'>)
