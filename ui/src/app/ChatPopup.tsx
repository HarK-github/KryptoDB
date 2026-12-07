import React, { useCallback, useEffect, useRef, useState } from "react";
import { Bot, Check, ChevronDown, GripHorizontal, RefreshCw, RotateCcw, Send, Shield, SlidersHorizontal, X, Zap } from 'lucide-react';
import {
    ACTIVE_AGENT_CHANGED, API_KEY_CHANGED, apiFetch, chatSocketUrl, errorDetail, getActiveAgent, getApiKey,
    normalizeAgents, postJson, setActiveAgent, type BackendAgent, type Selection,
} from '@/lib/api'

function ScopeChip({ name }: { name: string }) { return <span className={`scope-chip scope-${name.toLowerCase().replace(/[^a-z]/g, '-')}`}><span className="scope-mark" />{name}</span> }
function Button({ children, className = '', onClick, title, style }: { children: React.ReactNode; className?: string; onClick?: () => void; title?: string; style?: React.CSSProperties }) { return <button title={title} onClick={onClick} style={style} className={`ui-button ${className}`}>{children}</button> }

function newThreadId(): string {
    const bytes = crypto.getRandomValues(new Uint8Array(8))
    return 'session_' + Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}

/** What actually happened to a requested write or removal, as reported by the backend. */
type MemoryEvent = {
    event_id: string
    event_type: 'MEMORY_COMMIT' | 'MEMORY_REVOKE' | 'MEMORY_QUESTION'
    fact_id?: string | null
    status: 'SUCCESS' | 'ERROR' | 'CONFLICT' | 'REJECTED' | 'NOT_FOUND' | 'AMBIGUOUS' | 'SCOPE_REQUIRED' | 'OPEN'
    subject?: string | null
    predicate?: string | null
    object?: string | null
    scope?: string | null
    detail?: string | null
}

type CandidateFact = { subject?: string; predicate?: string; obj?: string; description?: string; quote?: string; scope?: string }

function memoryEventTitle(event: MemoryEvent): string {
    const fact = [event.subject, event.predicate, event.object].filter(Boolean).join(' ')
    if (event.status === 'SUCCESS') return `${event.event_type === 'MEMORY_REVOKE' ? 'Fact removed' : 'Fact committed'}: ${fact}`
    if (event.status === 'REJECTED') return `Write rejected by reviewer: ${fact}`
    if (event.status === 'CONFLICT') return `Conflicts with an existing fact: ${fact}`
    return `${event.event_type === 'MEMORY_REVOKE' ? 'Nothing removed' : 'Not saved'}: ${fact}`
}

/** The fact to open in the inspector; only a committed fact still exists to be opened. */
function storedFact(event: MemoryEvent): Selection | undefined {
    if (event.event_type !== 'MEMORY_COMMIT' || event.status !== 'SUCCESS' || !event.fact_id) return undefined
    return {
        type: 'fact', id: event.fact_id, sourceName: event.subject ?? '', targetName: event.object ?? '',
        predicate: event.predicate ?? '', scope: event.scope ?? 'default', status: 'active',
    }
}

function toMemoryItem(event: MemoryEvent): ChatItem {
    // "Is Bob the same as Bob Smith?" is something the agent says, to be answered in the chat
    if (event.event_type === 'MEMORY_QUESTION') return { id: event.event_id, role: 'agent', text: event.detail || '' }
    return { id: event.event_id, role: 'system', type: event.status === 'SUCCESS' ? 'committed' : 'write_rejected', scope: event.scope || 'AUTO', reason: event.detail || undefined, title: memoryEventTitle(event), fact: storedFact(event) }
}

type ChatItem =
    | { id: string; role: 'user'; text: string }
    | { id: string; role: 'agent'; text: string; steps?: string[]; isThinkingCollapsed?: boolean }
    | { id: string; role: 'system'; type: 'recalled' | 'denied' | 'committed' | 'write_rejected'; count?: number; scope: string; reason?: string; title?: string; fact?: Selection }

export default function AgentActivityModal({ onClose, onSelectNode }: { onClose: () => void; onSelectNode?: (selection: Selection) => void }) {
    const [pendingState, setPendingState] = useState<'pending' | 'submitting' | null>(null)
    const [pendingFact, setPendingFact] = useState<{ tuple: string; scope: string; subject?: string; predicate?: string; obj?: string; description?: string; quote?: string } | null>(null)
    const [approvalError, setApprovalError] = useState('')
    const showPendingFact = (fact: CandidateFact) => {
        const { subject = '', predicate = '', obj = '' } = fact
        setPendingFact({
            subject, predicate, obj,
            description: fact.description || `${subject} ${predicate} ${obj}`.trim(),
            quote: fact.quote || '',
            tuple: `(${subject}, ${predicate}, ${obj})`,
            scope: fact.scope || 'AUTO'
        })
        setApprovalError('')
        setPendingState('pending')
    }
    const [inputMsg, setInputMsg] = useState('')
    const [isSending, setIsSending] = useState(false)
    const [threadId, setThreadId] = useState(newThreadId)
    const [chosenScope, setCurrentScope] = useState('AUTO')
    const [showScopePicker, setShowScopePicker] = useState(false)
    const [agentsLoading, setAgentsLoading] = useState(true)
    const [agentsError, setAgentsError] = useState('')
    const [messages, setMessages] = useState<ChatItem[]>([])

    const [selectedAgent, setSelectedAgent] = useState(getActiveAgent)
    const [availableAgents, setAvailableAgents] = useState<BackendAgent[]>([])
    const availableScopes = ['AUTO', ...(availableAgents.find(a => a.id === selectedAgent)?.allowed_scopes ?? []).filter(s => s !== '*')]
    const currentScope = availableScopes.includes(chosenScope) ? chosenScope : 'AUTO'
    const [showAgentPicker, setShowAgentPicker] = useState(false)

    const [selectedModel, setSelectedModel] = useState('')
    const [availableModels, setAvailableModels] = useState<string[]>([])
    const [showModelPicker, setShowModelPicker] = useState(false)
    const [ollamaUrl, setOllamaUrl] = useState('')

    const [apiKey, setApiKeyState] = useState(getApiKey)
    const [socketStatus, setWsStatus] = useState<'connecting' | 'connected' | 'disconnected' | 'unauthorized'>('connecting')
    // Not ready until the agent is known: choosing one starts a new thread
    const wsStatus = !apiKey ? 'unauthorized' : agentsLoading ? 'connecting' : socketStatus
    const failedAttemptsRef = useRef(0)
    const [wsRetryCount, setWsRetryCount] = useState(0)

    const wsRef = useRef<WebSocket | null>(null)
    const messagesEndRef = useRef<HTMLDivElement>(null)
    // Keep model output out of the transcript until the backend has completed
    // recall and reasoning. This prevents pre-tool text such as "I don't
    // know" from flashing before the memory query returns.
    const pendingAgentTextRef = useRef('')

    useEffect(() => {
        messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
    }, [messages])

    useEffect(() => {
        const syncKey = () => setApiKeyState(getApiKey())
        window.addEventListener(API_KEY_CHANGED, syncKey)
        return () => window.removeEventListener(API_KEY_CHANGED, syncKey)
    }, [])

    useEffect(() => {
        if (!apiKey) return
        let retryTimer: ReturnType<typeof setTimeout> | undefined
        const ws = new WebSocket(chatSocketUrl(threadId, apiKey))
        wsRef.current = ws

        ws.onopen = () => {
            failedAttemptsRef.current = 0
            setWsStatus('connected')
        }
        ws.onclose = (event) => {
            wsRef.current = null
            setIsSending(false)
            if (event.code === 4401) {
                setWsStatus('unauthorized') // the key is invalid, so retrying cannot help
                return
            }
            setWsStatus('disconnected')
            const delay = Math.min(30_000, 1000 * 2 ** failedAttemptsRef.current++)
            retryTimer = setTimeout(() => setWsRetryCount(c => c + 1), delay)
        }

        ws.onmessage = (e) => {
            const data = JSON.parse(e.data)
            if (data.type === "denied") {
                const denial = String(data.reason || data.detail || 'Unauthorized')
                const identityMismatch = denial.match(/Agent identity '([^']+)' cannot act as '([^']+)'/)
                if (identityMismatch) {
                    const authenticatedAgent = identityMismatch[1]
                    setActiveAgent(authenticatedAgent)
                    setMessages(prev => [...prev, {
                        id: String(Date.now()) + Math.random(),
                        role: 'agent',
                        text: `This API key is bound to "${authenticatedAgent}". I switched the chat identity; please retry your message.`
                    }])
                } else {
                    setMessages(prev => [...prev, { id: String(Date.now()) + Math.random(), role: 'agent', text: `Access denied: ${denial}` }])
                }
                setIsSending(false)
                return
            }
            if (data.type === 'agent_status') {
                setMessages(prev => {
                    const idx = prev.findIndex(m => m.id === 'streaming')
                    if (idx !== -1) {
                        const target = prev[idx]
                        if (target.role !== 'agent') return prev
                        const updated = { ...target, steps: [...(target.steps || []), data.status] }
                        const newArr = [...prev]
                        newArr[idx] = updated
                        return newArr
                    } else {
                        return [...prev, { id: 'streaming', role: 'agent', text: '', steps: [data.status], isThinkingCollapsed: false }]
                    }
                })
            } else if (data.type === 'agent_token') {
                let newText = pendingAgentTextRef.current
                
                let contentText = ''
                if (typeof data.content === 'string') {
                    contentText = data.content
                } else if (Array.isArray(data.content)) {
                    contentText = data.content.map((b: { text?: string }) => b.text || '').join('')
                } else if (data.content) {
                    contentText = String(data.content)
                }

                if (data.is_chunk === false) {
                    if (contentText) {
                        newText = contentText
                    }
                } else {
                    newText += contentText
                }
                
                pendingAgentTextRef.current = newText
                
                setMessages(prev => {
                    const idx = prev.findIndex(m => m.id === 'streaming')
                    if (idx !== -1) {
                        const target = prev[idx]
                        if (target.role === 'agent') {
                            const updated: ChatItem = { ...target, text: newText }
                            const newArr = [...prev]
                            newArr[idx] = updated
                            return newArr
                        }
                    }
                    return [...prev, { id: 'streaming', role: 'agent', text: newText, steps: [], isThinkingCollapsed: false }]
                })
            } else if (data.type === 'recall_event') {
                setMessages(prev => [...prev, { id: String(Date.now()) + Math.random(), role: 'system', type: 'recalled', count: data.count, scope: data.scope }])
            } else if (data.type === 'denial_event') {
                setMessages(prev => [...prev, { id: String(Date.now()) + Math.random(), role: 'system', type: 'denied', scope: data.scope, reason: data.reason }])
            } else if (data.type === 'pending_approval') {
                showPendingFact(data.fact)
            } else if (data.type === 'memory_event') {
                setMessages(prev => [...prev, toMemoryItem(data.event)])
            } else if (data.type === 'error') {
                setIsSending(false)
                setMessages(prev => [...prev, {
                    id: String(Date.now()) + Math.random(),
                    role: 'agent',
                    text: data.message || 'The agent could not complete this request.'
                }])
            } else if (data.type === 'done') {
                setIsSending(false)
                const finalText = pendingAgentTextRef.current
                pendingAgentTextRef.current = ''
                
                setMessages(prev => {
                    const idx = prev.findIndex(m => m.id === 'streaming')
                    if (idx !== -1) {
                        const target = prev[idx]
                        const updated = { ...target, id: String(Date.now()) + Math.random(), text: finalText, isThinkingCollapsed: true }
                        const newArr = [...prev]
                        newArr[idx] = updated
                        return newArr
                    }
                    if (finalText) {
                        return [...prev, { id: String(Date.now()) + Math.random(), role: 'agent', text: finalText, isThinkingCollapsed: true }]
                    }
                    return prev
                })
            }
        }
        
        return () => {
            // Closing on purpose must not schedule a reconnect
            ws.onopen = ws.onmessage = ws.onclose = null
            clearTimeout(retryTimer)
            ws.close()
        }
    }, [apiKey, threadId, wsRetryCount])

    // Dragging & Resizing States
    const [size, setSize] = useState(() => ({
        width: Math.min(440, window.innerWidth - 32),
        height: Math.min(560, window.innerHeight - 80),
    }))
    const [position, setPosition] = useState(() => ({
        x: Math.max(16, window.innerWidth - size.width - 24),
        y: Math.max(16, window.innerHeight - size.height - 24),
    }))
    const [isDragging, setIsDragging] = useState(false)
    const [isResizing, setIsResizing] = useState<string | null>(null)

    const dragStartRef = useRef<{ startX: number; startY: number; posX: number; posY: number } | null>(null)
    const resizeStartRef = useRef<{
        handle: string
        startX: number
        startY: number
        startWidth: number
        startHeight: number
        startXPos: number
        startYPos: number
    } | null>(null)

    const handleDragStart = (e: React.MouseEvent) => {
        if ((e.target as HTMLElement).closest('button, input, select, .model-picker-popover, .drag-ignore')) {
            return
        }
        e.preventDefault()
        setIsDragging(true)
        const currentX = position.x
        const currentY = position.y
        dragStartRef.current = {
            startX: e.clientX,
            startY: e.clientY,
            posX: currentX,
            posY: currentY
        }
    }

    useEffect(() => {
        if (!isDragging) return

        const handleMouseMove = (e: MouseEvent) => {
            if (!dragStartRef.current) return
            const dx = e.clientX - dragStartRef.current.startX
            const dy = e.clientY - dragStartRef.current.startY
            const newX = Math.max(8, Math.min(window.innerWidth - size.width - 8, dragStartRef.current.posX + dx))
            const newY = Math.max(8, Math.min(window.innerHeight - size.height - 8, dragStartRef.current.posY + dy))
            setPosition({ x: newX, y: newY })
        }

        const handleMouseUp = () => {
            setIsDragging(false)
            dragStartRef.current = null
        }

        window.addEventListener('mousemove', handleMouseMove)
        window.addEventListener('mouseup', handleMouseUp)
        return () => {
            window.removeEventListener('mousemove', handleMouseMove)
            window.removeEventListener('mouseup', handleMouseUp)
        }
    }, [isDragging, size])

    const handleResizeStart = (e: React.MouseEvent, handle: string) => {
        e.preventDefault()
        e.stopPropagation()
        setIsResizing(handle)
        const currentX = position.x
        const currentY = position.y
        resizeStartRef.current = {
            handle,
            startX: e.clientX,
            startY: e.clientY,
            startWidth: size.width,
            startHeight: size.height,
            startXPos: currentX,
            startYPos: currentY
        }
    }

    useEffect(() => {
        if (!isResizing) return

        const handleMouseMove = (e: MouseEvent) => {
            if (!resizeStartRef.current) return
            const { handle, startX, startY, startWidth, startHeight, startXPos, startYPos } = resizeStartRef.current
            const dx = e.clientX - startX
            const dy = e.clientY - startY

            const MIN_W = 300
            const MIN_H = 320
            const MAX_W = Math.max(MIN_W, window.innerWidth - 24)
            const MAX_H = Math.max(MIN_H, window.innerHeight - 24)

            let newW = startWidth
            let newH = startHeight
            let newX = startXPos
            let newY = startYPos

            if (handle.includes('e')) {
                newW = Math.min(MAX_W, Math.max(MIN_W, startWidth + dx))
            }
            if (handle.includes('s')) {
                newH = Math.min(MAX_H, Math.max(MIN_H, startHeight + dy))
            }
            if (handle.includes('w')) {
                const rawW = startWidth - dx
                newW = Math.min(MAX_W, Math.max(MIN_W, rawW))
                newX = startXPos + (startWidth - newW)
            }
            if (handle.includes('n')) {
                const rawH = startHeight - dy
                newH = Math.min(MAX_H, Math.max(MIN_H, rawH))
                newY = startYPos + (startHeight - newH)
            }

            setSize({ width: newW, height: newH })
            setPosition({ x: newX, y: newY })
        }

        const handleMouseUp = () => {
            setIsResizing(null)
            resizeStartRef.current = null
        }

        window.addEventListener('mousemove', handleMouseMove)
        window.addEventListener('mouseup', handleMouseUp)
        return () => {
            window.removeEventListener('mousemove', handleMouseMove)
            window.removeEventListener('mouseup', handleMouseUp)
        }
    }, [isResizing])

    const handleResetChat = useCallback(() => {
        setThreadId(newThreadId())
        setWsStatus('connecting')
        setMessages([])
        setIsSending(false)
        setPendingState(null)
        setPendingFact(null)
        pendingAgentTextRef.current = ''
    }, [])

    // Every agent change arrives here, whether made in this window or on the Agents page
    useEffect(() => {
        const syncAgent = () => {
            const agent = getActiveAgent()
            if (agent === selectedAgent) return
            setSelectedAgent(agent)
            handleResetChat() // a thread belongs to the agent that started it
        }
        window.addEventListener(ACTIVE_AGENT_CHANGED, syncAgent)
        return () => window.removeEventListener(ACTIVE_AGENT_CHANGED, syncAgent)
    }, [selectedAgent, handleResetChat])

    useEffect(() => {
        apiFetch('/agents')
            .then(async res => {
                if (!res.ok) throw new Error(await errorDetail(res))
                const list = normalizeAgents(await res.json())
                setAvailableAgents(list)
                setAgentsError(list.length > 0 ? '' : 'No agent identities are registered with the gateway.')
                if (list.length > 0 && !list.some(agent => agent.id === getActiveAgent())) setActiveAgent(list[0].id)
            })
            .catch((e: Error) => setAgentsError(e.message))
            .finally(() => setAgentsLoading(false))
    }, [apiKey])

    const handleSelectAgent = (agentName: string) => {
        setActiveAgent(agentName)
        setShowAgentPicker(false)
    }

    useEffect(() => {
        apiFetch(`/chat/${threadId}/history`)
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                if (data && Array.isArray(data.messages) && data.messages.length > 0) {
                    const loaded: ChatItem[] = data.messages.map((m: { role: string; content: string }, idx: number) => ({
                        id: String(idx),
                        role: m.role === 'user' ? 'user' : 'agent',
                        text: m.content
                    }))
                    setMessages(loaded)
                }
            })
            .catch(() => {})

        apiFetch('/models')
            .then(r => r.ok ? r.json() : null)
            .then(data => {
                if (data) {
                    if (data.active_model) setSelectedModel(data.active_model)
                    if (data.available_models && Array.isArray(data.available_models)) setAvailableModels(data.available_models)
                    if (data.ollama_url) setOllamaUrl(data.ollama_url)
                }
            })
            .catch(() => {})
    }, [threadId])

    const handleSelectModel = async (model: string) => {
        setShowModelPicker(false)
        const failure = await postJson('/config/model', { model })
            .then(async res => res.ok ? '' : await errorDetail(res))
            .catch(() => 'The server could not be reached.')
        if (failure) {
            setMessages(prev => [...prev, { id: crypto.getRandomValues(new Uint32Array(2)).join('-'), role: 'agent', text: `The model was not changed: ${failure}` }])
        } else {
            setSelectedModel(model)
        }
    }

    // The card stays open until the backend confirms the decision; results come from its events.
    const submitDecision = async (approved: boolean) => {
        setPendingState('submitting')
        setApprovalError('')
        try {
            const res = await postJson('/agent/approve', { thread_id: threadId, approved })
            if (!res.ok) {
                setApprovalError(res.status === 403
                    ? 'Only an admin key can approve or reject this write.'
                    : await errorDetail(res))
                setPendingState('pending')
                return
            }
            const data = await res.json()
            setMessages(prev => [...prev, ...(data.system_events as MemoryEvent[]).map(toMemoryItem)])
            if (data.pending_interrupts.length > 0) {
                showPendingFact(data.pending_interrupts[0].candidate_fact)
            } else {
                setPendingState(null)
                setPendingFact(null)
            }
        } catch {
            setApprovalError('Could not reach the server. The write is still pending.')
            setPendingState('pending')
        }
    }

    const handleSendMessage = async () => {
        if (!inputMsg.trim()) return
        
        if (wsStatus !== 'connected' || wsRef.current?.readyState !== WebSocket.OPEN) {
            const text = wsStatus === 'unauthorized'
                ? 'Not connected: set a valid API key under Agents & Access.'
                : 'Not connected to the server. Reconnecting; please try again in a moment.'
            setMessages(prev => [...prev, { id: String(Date.now()), role: 'agent', text }])
            return
        }
        
        const userText = inputMsg
        setInputMsg('')
        setIsSending(true)
        pendingAgentTextRef.current = ''

        const userMsgId = String(Date.now())
        setMessages(prev => [...prev, { id: userMsgId, role: 'user', text: userText }])

        try {
            wsRef.current.send(JSON.stringify({
                message: userText,
                agent_id: selectedAgent,
                user_scope: currentScope
            }))
        } catch (e) {
            console.error('WS send error', e)
            setIsSending(false)
        }
    }

    return (
        <div
            className={`agent-activity-floating-popup ${isDragging ? 'is-dragging' : ''}`}
            style={{
                position: 'fixed',
                left: `${position.x}px`,
                top: `${position.y}px`,
                width: `${size.width}px`,
                height: `${size.height}px`,
            }}
        >
            {/* Resize Handles */}
            <div className="resize-handle resize-handle-nw" onMouseDown={(e) => handleResizeStart(e, 'nw')} />
            <div className="resize-handle resize-handle-ne" onMouseDown={(e) => handleResizeStart(e, 'ne')} />
            <div className="resize-handle resize-handle-sw" onMouseDown={(e) => handleResizeStart(e, 'sw')} />
            <div className="resize-handle resize-handle-se" onMouseDown={(e) => handleResizeStart(e, 'se')} />
            <div className="resize-handle resize-handle-n" onMouseDown={(e) => handleResizeStart(e, 'n')} />
            <div className="resize-handle resize-handle-s" onMouseDown={(e) => handleResizeStart(e, 's')} />
            <div className="resize-handle resize-handle-w" onMouseDown={(e) => handleResizeStart(e, 'w')} />
            <div className="resize-handle resize-handle-e" onMouseDown={(e) => handleResizeStart(e, 'e')} />

            {/* Header */}
            <div className="activity-header" onMouseDown={handleDragStart}>
                <div className="activity-header-top">
                    <div className="session-title-group">
                        <span className="drag-grip" title="Drag to move chat window">
                            <GripHorizontal size={14} />
                        </span>
                        <span className="live-badge" title={wsStatus === 'connected' ? 'Connected' : wsStatus === 'connecting' ? 'Connecting...' : wsStatus === 'unauthorized' ? 'No valid API key' : 'Offline (reconnecting)'}>
                            <span className={`status-dot ${wsStatus === 'connected' ? 'active' : wsStatus === 'connecting' ? 'pending' : 'failed'}`} /> 
                            {wsStatus === 'connected' ? 'live' : wsStatus === 'connecting' ? 'connecting' : wsStatus === 'unauthorized' ? 'no access' : 'offline'}
                        </span>
                        <span className="session-id">{threadId}</span>
                    </div>
                    <div className="header-actions-group drag-ignore">
                        <button className="header-action-btn" onClick={handleResetChat} title="New conversation">
                            <RotateCcw size={13} />
                        </button>
                        <button className="header-action-btn" onClick={onClose} title="Minimize chat">
                            <X size={14} />
                        </button>
                    </div>
                </div>

                <div className="activity-header-toolbar drag-ignore">
                    <button
                        className="model-selector-badge"
                        onClick={() => { setShowScopePicker(!showScopePicker); setShowAgentPicker(false); setShowModelPicker(false); }}
                        title="Scope Routing Mode"
                    >
                        <Shield size={11} className="zap-icon" style={{ color: '#4facfe' }} />
                        <span>{currentScope === 'AUTO' ? 'Auto (LangGraph)' : currentScope}</span>
                        <ChevronDown size={10} />
                    </button>
                    <button
                        className="model-selector-badge"
                        onClick={() => { setShowAgentPicker(!showAgentPicker); setShowScopePicker(false); setShowModelPicker(false); }}
                        title="Select Agent Identity"
                    >
                        <Bot size={11} className="zap-icon" style={{ color: '#57dfae' }} />
                        <span>{selectedAgent}</span>
                        <ChevronDown size={10} />
                    </button>
                    <button
                        className="model-selector-badge"
                        onClick={() => { setShowModelPicker(!showModelPicker); setShowScopePicker(false); setShowAgentPicker(false); }}
                        title="Select LLM Model"
                    >
                        <Zap size={11} className="zap-icon" />
                        <span>{selectedModel || 'No model loaded'}</span>
                        <ChevronDown size={10} />
                    </button>
                </div>
            </div>

            {/* Scope Picker Popover */}
            {showScopePicker && (
                <div className="model-picker-popover">
                    <div className="model-picker-header">
                        <div className="model-picker-title">
                            <Shield size={14} />
                            <span>Memory Scope Routing</span>
                        </div>
                        <button className="close-picker-btn" onClick={() => setShowScopePicker(false)}><X size={14} /></button>
                    </div>
                    <div className="model-picker-sub">
                        LangGraph autonomously selects and queries the relevant authorized scopes based on context.
                    </div>
                    <div className="model-picker-list">
                        {availableScopes.map(s => (
                            <button
                                key={s}
                                className={`model-option ${currentScope === s ? 'selected' : ''}`}
                                onClick={() => { setCurrentScope(s); setShowScopePicker(false); }}
                            >
                                <div className="model-info">
                                    <span className="model-name">{s === 'AUTO' ? 'Auto (Autonomous LangGraph Routing)' : s}</span>
                                    <span className="model-tag">{s === 'AUTO' ? 'LangGraph AI' : 'Scope'}</span>
                                </div>
                                {currentScope === s && <Check size={14} className="check-icon" />}
                            </button>
                        ))}
                    </div>
                </div>
            )}

            {/* Agent Picker Popover */}
            {showAgentPicker && (
                <div className="model-picker-popover">
                    <div className="model-picker-header">
                        <div className="model-picker-title">
                            <Bot size={14} />
                            <span>Select Agent Identity</span>
                        </div>
                        <button className="close-picker-btn" onClick={() => setShowAgentPicker(false)}><X size={14} /></button>
                    </div>
                    <div className="model-picker-sub">
                        Requests will be authorized and logged under this agent identity.
                    </div>
                    <div className="model-picker-list">
                        {agentsLoading && <div className="agent-picker-state">Loading live agents…</div>}
                        {!agentsLoading && agentsError && <div className="agent-picker-state error">{agentsError}</div>}
                        {!agentsLoading && !agentsError && availableAgents.map(a => (
                            <button
                                key={a.id}
                                className={`model-option ${selectedAgent === a.id ? 'selected' : ''}`}
                                onClick={() => handleSelectAgent(a.id)}
                            >
                                <div className="model-info">
                                    <span className="model-name">{a.id}</span>
                                    <span className="model-tag">{a.allowed_scopes.length} authorized scope{a.allowed_scopes.length === 1 ? '' : 's'}</span>
                                </div>
                                {selectedAgent === a.id && <Check size={14} className="check-icon" />}
                            </button>
                        ))}
                    </div>
                </div>
            )}

            {/* Model Selector Popover */}
            {showModelPicker && (
                <div className="model-picker-popover">
                    <div className="model-picker-header">
                        <div className="model-picker-title">
                            <SlidersHorizontal size={14} />
                            <span>Select LLM Model</span>
                        </div>
                        <button className="close-picker-btn" onClick={() => setShowModelPicker(false)}><X size={14} /></button>
                    </div>
                    <div className="model-picker-sub">
                        Ollama Engine URL: <code>{ollamaUrl}</code>
                    </div>
                    <div className="model-picker-list">
                        {availableModels.map(m => (
                            <button
                                key={m}
                                className={`model-option ${selectedModel === m ? 'selected' : ''}`}
                                onClick={() => handleSelectModel(m)}
                            >
                                <div className="model-info">
                                    <span className="model-name">{m}</span>
                                    <span className="model-tag">{m.startsWith('gemini') ? 'Google Gemini (Free)' : m.startsWith('gpt') ? 'OpenAI Cloud' : m === 'deterministic-engine' ? 'KryptoDB Core Engine' : 'Ollama Model'}</span>
                                </div>
                                {selectedModel === m && <Check size={14} className="check-icon" />}
                            </button>
                        ))}
                    </div>
                </div>
            )}

            {/* Body Transcript */}
            <div className="activity-body">
                {messages.length === 0 && !isSending && (
                    <div className="empty-chat-state">
                        <Bot size={28} className="empty-chat-icon" />
                        <p className="empty-chat-title">KryptoDB Agent Active</p>
                        <span className="empty-chat-sub">Ask a query to perform graph memory recall or propose memory facts.</span>
                    </div>
                )}

                {messages.map(msg => {
                    if (msg.role === 'user') {
                        return (
                            <div key={msg.id} className="chat-turn user">
                                <div className="chat-bubble user-bubble">
                                    {msg.text}
                                </div>
                            </div>
                        )
                    }

                    if (msg.role === 'agent') {
                        return (
                            <div key={msg.id} className="chat-turn agent">
                                {msg.steps && msg.steps.length > 0 && (
                                    <div style={{ marginBottom: '8px', fontSize: '0.85em', color: 'var(--muted-foreground)', background: 'var(--surface)', padding: '8px 12px', borderRadius: '2px', border: '1px solid var(--border)' }}>
                                        <div 
                                            style={{ cursor: 'pointer', display: 'flex', alignItems: 'center', gap: '6px', userSelect: 'none' }}
                                            onClick={() => setMessages(prev => prev.map(m => m.id === msg.id && m.role === 'agent' ? { ...m, isThinkingCollapsed: !m.isThinkingCollapsed } : m))}
                                        >
                                            <ChevronDown size={12} style={{ transform: msg.isThinkingCollapsed ? 'rotate(-90deg)' : 'rotate(0deg)', transition: 'transform 0.2s' }} />
                                            <span style={{ fontWeight: 600 }}>Thinking Process</span>
                                        </div>
                                        {!msg.isThinkingCollapsed && (
                                            <div style={{ marginTop: '8px', paddingLeft: '18px', display: 'flex', flexDirection: 'column', gap: '6px', borderLeft: '1px solid rgba(255,255,255,0.1)', marginLeft: '5px' }}>
                                                {msg.steps.map((s, i) => <div key={i}>{s}</div>)}
                                            </div>
                                        )}
                                    </div>
                                )}
                                {msg.text && (
                                    <div className="chat-bubble agent-bubble">
                                        {msg.text}
                                    </div>
                                )}
                            </div>
                        )
                    }

                    if (msg.role === 'system') {
                        return (
                            <div
                                key={msg.id}
                                className={`inline-narration ${msg.type}`}
                                onClick={msg.fact && onSelectNode ? () => onSelectNode(msg.fact!) : undefined}
                                title={msg.fact ? 'Show this fact in the graph' : undefined}
                            >
                                <span className="narration-title">
                                    ↳ {msg.type === 'recalled'
                                        ? `recalled ${msg.count || 1} fact${(msg.count || 1) > 1 ? 's' : ''}`
                                        : msg.title
                                        ? msg.title
                                        : 'recall denied'}
                                </span>
                                <div className="narration-meta">
                                    <ScopeChip name={msg.scope} />
                                    {msg.reason && <span className="reason-badge">reason: {msg.reason}</span>}
                                </div>
                            </div>
                        )
                    }

                    return null
                })}

                {/* Inline Pending Approval Card */}
                {pendingState && pendingFact && (
                    <div className="pending-approval-card">
                        <div className="pending-card-header">
                            <span className="pulsing-dot" />
                            <span>pending approval</span>
                        </div>
                        <div className="pending-fact-statement" style={{ fontWeight: 600, fontSize: '13px', margin: '6px 0 2px 0' }}>
                            {pendingFact.description || pendingFact.tuple}
                        </div>
                        <div className="pending-fact-tuple" style={{ fontSize: '11px', color: '#94a3b8' }}>
                            Tuple: {pendingFact.tuple}
                        </div>
                        {pendingFact.quote && (
                            <div className="pending-quote" style={{ fontSize: '11px', fontStyle: 'italic', color: '#cbd5e1', margin: '4px 0', borderLeft: '2px solid #38bdf8', paddingLeft: '6px' }}>
                                Quote: &ldquo;{pendingFact.quote}&rdquo;
                            </div>
                        )}
                        <div className="pending-scope-row" style={{ marginTop: '4px' }}>
                            <span>scope:</span>
                            <ScopeChip name={pendingFact.scope} />
                        </div>
                        {approvalError && <div role="alert" style={{ fontSize: '12px', margin: '6px 0' }}>{approvalError}</div>}
                        {pendingState === 'submitting' ? (
                            <div className="pending-actions">Submitting…</div>
                        ) : (
                            <div className="pending-actions">
                                <Button className="danger" onClick={() => submitDecision(false)}>Reject</Button>
                                <Button className="primary" onClick={() => submitDecision(true)}>Approve & Write</Button>
                            </div>
                        )}
                    </div>
                )}
                <div ref={messagesEndRef} />
            </div>

            {/* Bottom Input Bar */}
            <div className="chat-input-bar">
                <input
                    type="text"
                    value={inputMsg}
                    onChange={e => setInputMsg(e.target.value)}
                    onKeyDown={e => e.key === 'Enter' && handleSendMessage()}
                    placeholder="Ask about the graph..."
                />
                <button className="send-btn" onClick={handleSendMessage} aria-label="Send message">
                    {isSending ? <RefreshCw className="animate-spin" size={15} /> : <Send size={15} />}
                </button>
            </div>
        </div>
    )
}

