"use client";

import React, { useEffect, useState, useRef, useCallback } from "react";
import { Maximize2, Plus, RefreshCw, Minus } from "lucide-react";
import { API_KEY_CHANGED, apiFetch, errorDetail, type GraphEdge, type GraphNode, type Selection } from "@/lib/api";

export type TraversalStep = { edgeId: string };

type LiveGraphProps = {
  selected: Selection | null;
  onSelect: (selection: Selection | null) => void;
  activeTraversal: TraversalStep[];
  refreshKey: number;
};

type RenderNode = {
  id: string;
  label: string;
  x: number;
  y: number;
  radius: number;
  color: string;
  isCluster?: boolean;
  clusterScope?: string;
  collapsed?: boolean;
  memberCount?: number;
  angle?: number;
  raw?: GraphNode;
};

type RenderEdge = {
  id: string;
  source: string;
  target: string;
  isRadial?: boolean;
  isCross?: boolean;
  raw?: GraphEdge;
};

const PALETTE = ["#1B4D5C", "#3B5B78", "#4D735D", "#796C54", "#9E5640"];

const getScopeColor = (scope: string) => {
  if (!scope) return PALETTE[0];
  let hash = 0;
  for (let i = 0; i < scope.length; i++) hash = (hash * 31 + scope.charCodeAt(i)) | 0;
  return PALETTE[Math.abs(hash) % PALETTE.length];
};

export default function LiveGraph({ selected, onSelect, activeTraversal, refreshKey }: LiveGraphProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);

  const [rawNodes, setRawNodes] = useState<GraphNode[]>([]);
  const [rawEdges, setRawEdges] = useState<GraphEdge[]>([]);
  const [collapsedClusters, setCollapsedClusters] = useState<Set<string>>(new Set());
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [snapshotState, setSnapshotState] = useState<"loading" | "ready" | "empty" | "error">("loading");
  const [snapshotError, setSnapshotError] = useState("");
  const [scopes, setScopes] = useState<Set<string>>(new Set());

  // Camera transform: world -> screen: sx = wx * zoom + panX
  const camRef = useRef({ panX: 0, panY: 0, zoom: 1 });
  const dragRef = useRef<{ active: boolean; startX: number; startY: number; origPanX: number; origPanY: number; moved: boolean }>({
    active: false,
    startX: 0,
    startY: 0,
    origPanX: 0,
    origPanY: 0,
    moved: false,
  });

  const renderDataRef = useRef<{ nodes: RenderNode[]; edges: RenderEdge[] }>({ nodes: [], edges: [] });

  const loadSnapshot = useCallback(async () => {
    try {
      const res = await apiFetch("/graph/snapshot");
      if (!res.ok) {
        if (res.status === 401 || res.status === 403) {
          throw new Error("Graph access is not authorized. Check that this API key has graph:read access.");
        }
        throw new Error(await errorDetail(res));
      }
      const data = await res.json();
      const nodes: GraphNode[] = data.nodes || [];
      const edges: GraphEdge[] = data.edges || [];

      setRawNodes(nodes);
      setRawEdges(edges);

      const nextScopes = new Set<string>();
      edges.forEach((e) => {
        if (e.scope) nextScopes.add(e.scope);
      });
      setScopes(nextScopes);
      setSnapshotError("");
      setSnapshotState(nodes.length === 0 ? "empty" : "ready");
    } catch (err) {
      setRawNodes([]);
      setRawEdges([]);
      setSnapshotState("error");
      setSnapshotError(err instanceof Error ? err.message : "Failed to load graph snapshot.");
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- state changes only after the request returns
    void loadSnapshot();
  }, [loadSnapshot, refreshKey]);

  useEffect(() => {
    const onKeyChange = () => void loadSnapshot();
    window.addEventListener(API_KEY_CHANGED, onKeyChange);
    return () => window.removeEventListener(API_KEY_CHANGED, onKeyChange);
  }, [loadSnapshot]);

  // Build radial clustered layout whenever raw data or collapsed state changes
  const buildLayout = useCallback(() => {
    const nodeScopeMap = new Map<string, string>();
    rawEdges.forEach((e) => {
      const sc = e.scope || "default";
      if (!nodeScopeMap.has(e.source)) nodeScopeMap.set(e.source, sc);
      if (!nodeScopeMap.has(e.target)) nodeScopeMap.set(e.target, sc);
    });

    // Group nodes by scope
    const groups = new Map<string, GraphNode[]>();
    rawNodes.forEach((n) => {
      const sc = nodeScopeMap.get(n.id) || "default";
      if (!groups.has(sc)) groups.set(sc, []);
      groups.get(sc)!.push(n);
    });

    const scopeList = Array.from(groups.keys());
    const clusterRadius = scopeList.length > 1 ? 260 : 0;

    const rNodes: RenderNode[] = [];
    const rEdges: RenderEdge[] = [];
    const visibleNodeIds = new Set<string>();

    scopeList.forEach((sc, idx) => {
      const members = groups.get(sc) || [];
      const clusterId = `cluster:${sc}`;
      const isCollapsed = collapsedClusters.has(clusterId);

      const cAngle = (idx / Math.max(1, scopeList.length)) * Math.PI * 2 - Math.PI / 2;
      const cx = Math.cos(cAngle) * clusterRadius;
      const cy = Math.sin(cAngle) * clusterRadius;

      const hubRadius = Math.min(34, Math.max(20, 14 + members.length * 1.8));
      rNodes.push({
        id: clusterId,
        label: sc,
        x: cx,
        y: cy,
        radius: hubRadius,
        color: "#EAE6DA",
        isCluster: true,
        clusterScope: sc,
        collapsed: isCollapsed,
        memberCount: members.length,
      });
      visibleNodeIds.add(clusterId);

      if (!isCollapsed) {
        const ringRadius = Math.max(115, 70 + members.length * 14);
        members.forEach((m, mIdx) => {
          const angle = (mIdx / Math.max(1, members.length)) * Math.PI * 2 - Math.PI / 2;
          const mx = cx + Math.cos(angle) * ringRadius;
          const my = cy + Math.sin(angle) * ringRadius;
          rNodes.push({
            id: m.id,
            label: m.name || m.id,
            x: mx,
            y: my,
            radius: 13,
            color: getScopeColor(sc),
            angle,
            raw: m,
          });
          visibleNodeIds.add(m.id);
          rEdges.push({
            id: `radial:${clusterId}->${m.id}`,
            source: clusterId,
            target: m.id,
            isRadial: true,
          });
        });
      }
    });

    // Add actual fact edges (curved)
    rawEdges.forEach((e) => {
      const srcScope = nodeScopeMap.get(e.source) || "default";
      const tgtScope = nodeScopeMap.get(e.target) || "default";
      const srcId = visibleNodeIds.has(e.source) ? e.source : `cluster:${srcScope}`;
      const tgtId = visibleNodeIds.has(e.target) ? e.target : `cluster:${tgtScope}`;
      if (srcId === tgtId) return;
      rEdges.push({
        id: e.id,
        source: srcId,
        target: tgtId,
        isCross: true,
        raw: e,
      });
    });

    renderDataRef.current = { nodes: rNodes, edges: rEdges };
  }, [rawNodes, rawEdges, collapsedClusters]);

  useEffect(() => {
    buildLayout();
  }, [buildLayout]);

  const fitView = useCallback(() => {
    const canvas = canvasRef.current;
    const { nodes } = renderDataRef.current;
    if (!canvas || nodes.length === 0) return;

    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    nodes.forEach((n) => {
      minX = Math.min(minX, n.x - n.radius - 40);
      maxX = Math.max(maxX, n.x + n.radius + 40);
      minY = Math.min(minY, n.y - n.radius - 40);
      maxY = Math.max(maxY, n.y + n.radius + 40);
    });

    const dpr = window.devicePixelRatio || 1;
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    const gw = Math.max(1, maxX - minX);
    const gh = Math.max(1, maxY - minY);
    const zoom = Math.min(1.4, Math.min((w * 0.82) / gw, (h * 0.82) / gh));
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;

    camRef.current = {
      zoom,
      panX: w / 2 - cx * zoom,
      panY: h / 2 - cy * zoom,
    };
  }, []);

  useEffect(() => {
    if (snapshotState === "ready") {
      fitView();
    }
  }, [snapshotState, rawNodes, fitView]);

  // Draw loop
  const draw = useCallback(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const dpr = window.devicePixelRatio || 1;
    const w = canvas.width / dpr;
    const h = canvas.height / dpr;
    ctx.save();
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    // Match the exact background color of the rest of the UI
    ctx.fillStyle = "#FAF9F6";
    ctx.fillRect(0, 0, w, h);

    const { nodes, edges } = renderDataRef.current;
    if (nodes.length === 0) {
      ctx.restore();
      return;
    }

    const nodeMap = new Map(nodes.map((n) => [n.id, n]));
    const { panX, panY, zoom } = camRef.current;

    const activeEdgeSet = new Set(activeTraversal.map((s) => s.edgeId));
    const selectedNodeId = selected?.type === "node" ? selected.id : null;
    const selectedEdgeId = selected?.type === "fact" ? selected.id : null;
    const focusNodeId = hoveredId || selectedNodeId;

    const highlightedNodes = new Set<string>();
    const highlightedEdges = new Set<string>();

    if (focusNodeId) {
      highlightedNodes.add(focusNodeId);
      edges.forEach((e) => {
        if (!e.isRadial && (e.source === focusNodeId || e.target === focusNodeId)) {
          highlightedEdges.add(e.id);
          highlightedNodes.add(e.source);
          highlightedNodes.add(e.target);
        }
      });
    }
    if (selectedEdgeId) {
      highlightedEdges.add(selectedEdgeId);
      const se = edges.find((e) => e.id === selectedEdgeId);
      if (se) {
        highlightedNodes.add(se.source);
        highlightedNodes.add(se.target);
      }
    }
    activeEdgeSet.forEach((eid) => {
      highlightedEdges.add(eid);
      const ae = edges.find((e) => e.id === eid);
      if (ae) {
        highlightedNodes.add(ae.source);
        highlightedNodes.add(ae.target);
      }
    });

    ctx.save();
    ctx.translate(panX, panY);
    ctx.scale(zoom, zoom);

    // 1. Draw radial straight edges first
    edges.forEach((e) => {
      if (!e.isRadial) return;
      const src = nodeMap.get(e.source);
      const tgt = nodeMap.get(e.target);
      if (!src || !tgt) return;

      const dx = tgt.x - src.x;
      const dy = tgt.y - src.y;
      const dist = Math.hypot(dx, dy) || 1;
      const ux = dx / dist;
      const uy = dy / dist;

      const sx = src.x + ux * src.radius;
      const sy = src.y + uy * src.radius;
      const tx = tgt.x - ux * (tgt.radius + 3);
      const ty = tgt.y - uy * (tgt.radius + 3);

      ctx.beginPath();
      ctx.moveTo(sx, sy);
      ctx.lineTo(tx, ty);
      ctx.strokeStyle = "#B8B2A0";
      ctx.lineWidth = 1.1 / Math.sqrt(zoom);
      ctx.stroke();

      // Tiny arrowhead
      const headLen = 5;
      const ang = Math.atan2(ty - sy, tx - sx);
      ctx.beginPath();
      ctx.moveTo(tx, ty);
      ctx.lineTo(tx - headLen * Math.cos(ang - Math.PI / 7), ty - headLen * Math.sin(ang - Math.PI / 7));
      ctx.lineTo(tx - headLen * Math.cos(ang + Math.PI / 7), ty - headLen * Math.sin(ang + Math.PI / 7));
      ctx.closePath();
      ctx.fillStyle = "#B8B2A0";
      ctx.fill();
    });

    // 2. Draw curved cross/fact edges
    edges.forEach((e, idx) => {
      if (e.isRadial) return;
      const src = nodeMap.get(e.source);
      const tgt = nodeMap.get(e.target);
      if (!src || !tgt) return;

      const isHi = highlightedEdges.has(e.id);
      const mx = (src.x + tgt.x) / 2;
      const my = (src.y + tgt.y) / 2;
      const dx = tgt.x - src.x;
      const dy = tgt.y - src.y;
      const dist = Math.hypot(dx, dy) || 1;
      // Curve perpendicular offset
      const curveSign = idx % 2 === 0 ? 1 : -1;
      const offset = Math.min(90, dist * 0.28) * curveSign;
      const cpx = mx - (dy / dist) * offset;
      const cpy = my + (dx / dist) * offset;

      ctx.beginPath();
      ctx.moveTo(src.x, src.y);
      ctx.quadraticCurveTo(cpx, cpy, tgt.x, tgt.y);
      ctx.strokeStyle = isHi ? "#1B4D5C" : "rgba(22, 24, 29, 0.24)";
      ctx.lineWidth = (isHi ? 2.1 : 1.15) / Math.sqrt(zoom);
      ctx.stroke();
    });

    // 3. Draw nodes
    nodes.forEach((n) => {
      const isHi = highlightedNodes.has(n.id);

      // Polished uniform 3D node depth matching warm drafting-paper theme
      ctx.save();
      ctx.shadowColor = "rgba(22, 24, 29, 0.14)";
      ctx.shadowBlur = 6;
      ctx.shadowOffsetX = 0;
      ctx.shadowOffsetY = 2;

      ctx.beginPath();
      ctx.arc(n.x, n.y, n.radius, 0, Math.PI * 2);
      ctx.fillStyle = n.color;
      ctx.fill();
      ctx.restore();

      const grad = ctx.createRadialGradient(
        n.x - n.radius * 0.3,
        n.y - n.radius * 0.3,
        n.radius * 0.08,
        n.x,
        n.y,
        n.radius
      );
      grad.addColorStop(0, "rgba(255, 255, 255, 0.42)");
      grad.addColorStop(0.55, "rgba(255, 255, 255, 0)");
      grad.addColorStop(1, "rgba(22, 24, 29, 0.14)");

      ctx.beginPath();
      ctx.arc(n.x, n.y, n.radius, 0, Math.PI * 2);
      ctx.fillStyle = grad;
      ctx.fill();

      ctx.strokeStyle = n.isCluster ? "rgba(22, 24, 29, 0.16)" : (isHi ? "#1B4D5C" : "#FAF9F6");
      ctx.lineWidth = isHi && !n.isCluster ? 2 : 1.4;
      ctx.stroke();

      // Cluster '+' or '-' symbol + always show label
      if (n.isCluster) {
        ctx.fillStyle = "#16181D";
        ctx.font = "600 15px system-ui, -apple-system, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(n.collapsed ? "+" : "−", n.x, n.y + 0.5);

        const clusterText = n.collapsed ? `${n.label} (${n.memberCount})` : n.label;
        ctx.font = "600 11px system-ui, -apple-system, sans-serif";
        ctx.lineWidth = 3;
        ctx.strokeStyle = "rgba(250, 249, 246, 0.94)";
        ctx.strokeText(clusterText, n.x, n.y + n.radius + 13);
        ctx.fillStyle = "#4A4F59";
        ctx.fillText(clusterText, n.x, n.y + n.radius + 13);
      } else {
        // Always show full entity name with subtle paper halo for readability
        const ang = n.angle ?? 0;
        const lx = n.x + Math.cos(ang) * (n.radius + 8);
        const ly = n.y + Math.sin(ang) * (n.radius + 8);
        ctx.font = `${isHi ? "600" : "500"} 11px system-ui, -apple-system, sans-serif`;
        ctx.textAlign = Math.cos(ang) >= 0 ? "left" : "right";
        ctx.textBaseline = "middle";
        ctx.lineWidth = 3;
        ctx.strokeStyle = "rgba(250, 249, 246, 0.94)";
        ctx.strokeText(n.label, lx, ly);
        ctx.fillStyle = "#16181D";
        ctx.fillText(n.label, lx, ly);
      }
    });

    ctx.restore();
    ctx.restore();
  }, [activeTraversal, hoveredId, selected]);

  // Animation loop
  useEffect(() => {
    let raf: number;
    const loop = () => {
      draw();
      raf = requestAnimationFrame(loop);
    };
    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, [draw]);

  // Resize observer
  useEffect(() => {
    if (!containerRef.current || !canvasRef.current) return;
    const ro = new ResizeObserver(() => {
      if (containerRef.current && canvasRef.current) {
        const dpr = window.devicePixelRatio || 1;
        canvasRef.current.width = containerRef.current.offsetWidth * dpr;
        canvasRef.current.height = containerRef.current.offsetHeight * dpr;
        fitView();
      }
    });
    ro.observe(containerRef.current);
    return () => ro.disconnect();
  }, [fitView]);

  // Hit testing in world coords
  const screenToWorld = (sx: number, sy: number) => {
    const { panX, panY, zoom } = camRef.current;
    return { x: (sx - panX) / zoom, y: (sy - panY) / zoom };
  };

  const findNodeAt = (wx: number, wy: number): RenderNode | null => {
    const { nodes } = renderDataRef.current;
    for (let i = nodes.length - 1; i >= 0; i--) {
      const n = nodes[i];
      if (Math.hypot(wx - n.x, wy - n.y) <= n.radius + 4) return n;
    }
    return null;
  };

  const handleMouseDown = (e: React.MouseEvent<HTMLCanvasElement>) => {
    dragRef.current = {
      active: true,
      startX: e.clientX,
      startY: e.clientY,
      origPanX: camRef.current.panX,
      origPanY: camRef.current.panY,
      moved: false,
    };
  };

  const handleMouseMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;

    if (dragRef.current.active) {
      const dx = e.clientX - dragRef.current.startX;
      const dy = e.clientY - dragRef.current.startY;
      if (Math.hypot(dx, dy) > 3) dragRef.current.moved = true;
      camRef.current.panX = dragRef.current.origPanX + dx;
      camRef.current.panY = dragRef.current.origPanY + dy;
      return;
    }

    const { x, y } = screenToWorld(sx, sy);
    const hit = findNodeAt(x, y);
    setHoveredId(hit ? hit.id : null);
    e.currentTarget.style.cursor = hit ? "pointer" : "grab";
  };

  const handleMouseUp = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const wasMoved = dragRef.current.moved;
    dragRef.current.active = false;
    if (wasMoved) return;

    const rect = e.currentTarget.getBoundingClientRect();
    const { x, y } = screenToWorld(e.clientX - rect.left, e.clientY - rect.top);
    const hit = findNodeAt(x, y);

    if (!hit) {
      onSelect(null);
      return;
    }

    if (hit.isCluster) {
      setCollapsedClusters((prev) => {
        const next = new Set(prev);
        if (next.has(hit.id)) next.delete(hit.id);
        else next.add(hit.id);
        return next;
      });
      return;
    }

    if (hit.raw) {
      onSelect({ type: "node", ...hit.raw });
    }
  };

  const handleWheel = (e: React.WheelEvent<HTMLCanvasElement>) => {
    e.preventDefault();
    const rect = e.currentTarget.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.1 : 0.9;
    const oldZoom = camRef.current.zoom;
    const newZoom = Math.min(3.5, Math.max(0.25, oldZoom * factor));

    camRef.current.panX = sx - ((sx - camRef.current.panX) / oldZoom) * newZoom;
    camRef.current.panY = sy - ((sy - camRef.current.panY) / oldZoom) * newZoom;
    camRef.current.zoom = newZoom;
  };

  const zoomBy = (factor: number) => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const dpr = window.devicePixelRatio || 1;
    const sx = canvas.width / dpr / 2;
    const sy = canvas.height / dpr / 2;
    const oldZoom = camRef.current.zoom;
    const newZoom = Math.min(3.5, Math.max(0.25, oldZoom * factor));
    camRef.current.panX = sx - ((sx - camRef.current.panX) / oldZoom) * newZoom;
    camRef.current.panY = sy - ((sy - camRef.current.panY) / oldZoom) * newZoom;
    camRef.current.zoom = newZoom;
  };

  return (
    <div style={{ position: "relative", width: "100%", height: "100%", overflow: "hidden", background: "#FAF9F6" }}>
      {/* Scope Legend */}
      <div
        style={{
          position: "absolute",
          top: 12,
          left: 12,
          zIndex: 10,
          display: "flex",
          gap: 8,
          flexWrap: "wrap",
          pointerEvents: "none",
        }}
      >
        {Array.from(scopes).map((sc) => (
          <div
            key={sc}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              padding: "4px 8px",
              background: "rgba(255,255,255,0.92)",
              border: "1px solid #E2E8F0",
              borderRadius: 4,
              fontSize: 11,
              fontWeight: 500,
              color: "#334155",
            }}
          >
            <span style={{ width: 8, height: 8, borderRadius: "50%", background: getScopeColor(sc) }} />
            <span>{sc}</span>
          </div>
        ))}
      </div>

      {/* Controls */}
      <div style={{ position: "absolute", top: 12, right: 12, zIndex: 10, display: "flex", gap: 6 }}>
        <button onClick={() => zoomBy(1.2)} className="graph-ctrl-btn" title="Zoom In" style={{ background: "var(--surface, #FFF)", border: "1px solid var(--border, #CBD5E1)", color: "var(--ink, #334155)", borderRadius: 8, boxShadow: "0 1px 3px rgba(22, 24, 29, 0.08)", width: 28, height: 28, display: "flex", alignItems: "center", justifyContent: "center", cursor: "pointer" }}>
          <Plus size={14} />
        </button>
        <button onClick={() => zoomBy(0.8)} className="graph-ctrl-btn" title="Zoom Out" style={{ background: "var(--surface, #FFF)", border: "1px solid var(--border, #CBD5E1)", color: "var(--ink, #334155)", borderRadius: 8, boxShadow: "0 1px 3px rgba(22, 24, 29, 0.08)", width: 28, height: 28, display: "flex", alignItems: "center", justifyContent: "center", cursor: "pointer" }}>
          <Minus size={14} />
        </button>
        <button onClick={fitView} className="graph-ctrl-btn" title="Fit to View" style={{ background: "var(--surface, #FFF)", border: "1px solid var(--border, #CBD5E1)", color: "var(--ink, #334155)", borderRadius: 8, boxShadow: "0 1px 3px rgba(22, 24, 29, 0.08)", width: 28, height: 28, display: "flex", alignItems: "center", justifyContent: "center", cursor: "pointer" }}>
          <Maximize2 size={14} />
        </button>
        <button onClick={() => void loadSnapshot()} className="graph-ctrl-btn" title="Reload Graph" style={{ background: "var(--surface, #FFF)", border: "1px solid var(--border, #CBD5E1)", color: "var(--ink, #334155)", borderRadius: 8, boxShadow: "0 1px 3px rgba(22, 24, 29, 0.08)", padding: "0 10px", height: 28, display: "flex", alignItems: "center", gap: 5, fontSize: 11, fontWeight: 500, cursor: "pointer" }}>
          <RefreshCw size={12} /> Relayout
        </button>
      </div>

      {/* Canvas Container */}
      <div ref={containerRef} style={{ width: "100%", height: "100%", position: "relative" }}>
        <canvas
          ref={canvasRef}
          onMouseDown={handleMouseDown}
          onMouseMove={handleMouseMove}
          onMouseUp={handleMouseUp}
          onMouseLeave={() => {
            dragRef.current.active = false;
            setHoveredId(null);
          }}
          onWheel={handleWheel}
          style={{ width: "100%", height: "100%", display: "block" }}
        />

        {(snapshotState === "empty" || snapshotState === "error") && (
          <div
            style={{
              position: "absolute",
              inset: 0,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              padding: 24,
              textAlign: "center",
              pointerEvents: "none",
              color: "#475569",
              fontSize: 13,
            }}
          >
            <div style={{ maxWidth: 420, padding: "12px 16px", background: "rgba(255,255,255,0.94)", border: "1px solid #E2E8F0", borderRadius: 6 }}>
              {snapshotState === "error" ? snapshotError : "No graph nodes are available for this tenant."}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
