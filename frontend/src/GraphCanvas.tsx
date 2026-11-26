import { useEffect, useRef, useState } from "react";
import { forceSimulation, forceManyBody, forceLink, forceX, forceY, forceCollide, type SimulationNodeDatum, type SimulationLinkDatum } from "d3-force";
import { Plus, Minus, Scan, Download, MousePointer2, Tag } from "lucide-react";
import { colors, type GraphData, type GraphNode, type ComponentImpactData } from "./types";
interface Positioned extends GraphNode, SimulationNodeDatum { x: number; y: number; group: number }
interface Link extends SimulationLinkDatum<Positioned> { source: Positioned; target: Positioned; type: string }
interface Props { data: GraphData; selected: string | null; onSelect: (id: string | null) => void; highlight: boolean; focusId: string | null; simulation?: {data: ComponentImpactData; after: boolean} }
export default function GraphCanvas({ data, selected, onSelect, highlight, focusId, simulation }: Props) {
  const canvas = useRef<HTMLCanvasElement>(null), host = useRef<HTMLDivElement>(null);
  const world = useRef<{ nodes: Positioned[]; links: Link[] }>({ nodes: [], links: [] });
  const camera = useRef({ x: 0, y: 0, k: 1 });
  const drawRef = useRef<() => void>(() => { }), fitRef = useRef<() => void>(() => { });
  const [zoom, setZoom] = useState(100), [labels, setLabels] = useState(true), [hover, setHover] = useState<Positioned | null>(null);
  const state = useRef({ selected, highlight, labels, simulation }); state.current = { selected, highlight, labels, simulation };
  useEffect(() => {
    const components = data.nodes.filter(n => n.type === "Component");
    const groups = new Map(components.map((n, i) => [n.id, i]));
    for (let round = 0; round < 3; round++) for (const edge of data.edges) {
      if (groups.has(edge.target) && !groups.has(edge.source)) groups.set(edge.source, groups.get(edge.target)!);
      if (groups.has(edge.source) && !groups.has(edge.target)) groups.set(edge.target, groups.get(edge.source)!);
    }
    const count = Math.max(components.length, 6);
    const anchor = (g: number) => { const a = g / count * Math.PI * 2 - .7, r = 170 + (g % 3) * 85; return { x: Math.cos(a) * r * 1.35, y: Math.sin(a) * r }; };
    const nodes: Positioned[] = data.nodes.map((n, i) => { const group = groups.get(n.id) ?? i % count, center = anchor(group), a = i * 2.39996, r = 15 + Math.sqrt(i % 90) * 13; return { ...n, group, x: center.x + Math.cos(a) * r, y: center.y + Math.sin(a) * r }; });
    const byId = new Map(nodes.map(n => [n.id, n]));
    const links: Link[] = data.edges.filter(e => byId.has(e.source) && byId.has(e.target)).map(e => ({ source: byId.get(e.source)!, target: byId.get(e.target)!, type: e.type }));
    const simulation = forceSimulation(nodes).force("link", forceLink<Positioned, Link>(links).distance(e => e.type === "HAS" ? 37 : 70).strength(.16)).force("charge", forceManyBody().strength(-18).distanceMax(220)).force("collision", forceCollide<Positioned>().radius(n => n.type === "Component" ? 18 : 4)).force("x", forceX<Positioned>(n => anchor(n.group).x).strength(.045)).force("y", forceY<Positioned>(n => anchor(n.group).y).strength(.045)).stop();
    for (let i = 0; i < 180; i++) simulation.tick();
    world.current = { nodes, links };
    const el = canvas.current!, container = host.current!;
    function draw() {
      const context = el.getContext("2d")!;
      const { width, height } = container.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      if (el.width !== Math.round(width * dpr) || el.height !== Math.round(height * dpr)) { el.width = Math.round(width * dpr); el.height = Math.round(height * dpr); }
      context.setTransform(dpr, 0, 0, dpr, 0, 0); context.clearRect(0, 0, width, height);
      const { x, y, k } = camera.current;
      context.translate(x + width / 2, y + height / 2); context.scale(k, k);
      const { selected: chosen, highlight: isolate, labels: showLabels } = state.current;
      const scenario = state.current.simulation;
      const removed = new Set(scenario?.data.removed_ids || []);
      const fileImpact = new Map(scenario?.data.files.map(file=>[file.id,file]) || []);
      const hidden = (id:string)=>!!scenario?.after&&removed.has(id);
      const nodeColor = (node:Positioned)=>{const file=fileImpact.get(node.id);if(scenario&&file){if(!file.before_authors)return "#7c849a";if(scenario.after&&file.status==="uncovered")return "#ed929f";if(scenario.after&&file.status==="reduced")return "#d6b16e";}if(scenario&&!scenario.after&&removed.has(node.id))return "#ed929f";return colors[node.type]||"#aaa";};
      const adjacent = new Set<string>();
      if (chosen) { adjacent.add(chosen); links.forEach(l => { if (l.source.id === chosen || l.target.id === chosen) { adjacent.add(l.source.id); adjacent.add(l.target.id); } }); }
      for (const link of links) {
        if(hidden(link.source.id)||hidden(link.target.id))continue;
        const active = !chosen || link.source.id === chosen || link.target.id === chosen;
        context.beginPath(); context.moveTo(link.source.x, link.source.y); context.lineTo(link.target.x, link.target.y);
        context.strokeStyle = scenario&&!scenario.after&&removed.has(link.source.id)?"#ed929f":colors[link.source.type] || "#9a9ba8"; context.globalAlpha = active ? chosen ? .58 : .19 : isolate ? .015 : .07; context.lineWidth = (active && chosen ? 1.2 : .65) / Math.sqrt(k); context.stroke();
        if (chosen && active && k > .75) {
          const dx = link.target.x - link.source.x, dy = link.target.y - link.source.y, length = Math.hypot(dx, dy) || 1;
          const endX = link.target.x - dx / length * 8, endY = link.target.y - dy / length * 8, angle = Math.atan2(dy, dx);
          context.beginPath(); context.moveTo(endX, endY); context.lineTo(endX - 5 * Math.cos(angle - .4), endY - 5 * Math.sin(angle - .4)); context.moveTo(endX, endY); context.lineTo(endX - 5 * Math.cos(angle + .4), endY - 5 * Math.sin(angle + .4)); context.stroke();
        }
      }
      for (const n of nodes) {
        if(hidden(n.id))continue;
        const file=fileImpact.get(n.id);
        const active = !chosen || adjacent.has(n.id), isSelected = n.id === chosen;
        context.globalAlpha = active ? 1 : isolate ? .08 : .38;
        const radius = n.type === "Component" ? 5.8 : n.type === "Developer" ? 4.1 : scenario&&file ? 5 : 2.3;
        if (isSelected || n.type === "Component") { context.beginPath(); context.arc(n.x, n.y, radius + (isSelected ? 8 : 5), 0, Math.PI * 2); context.fillStyle = nodeColor(n) + "18"; context.fill(); }
        context.beginPath(); context.arc(n.x, n.y, radius, 0, Math.PI * 2); context.fillStyle = nodeColor(n); context.fill();
        if(scenario&&file){context.beginPath();context.arc(n.x,n.y,radius+3,0,Math.PI*2);context.strokeStyle=nodeColor(n);context.lineWidth=1/Math.sqrt(k);if(scenario.after&&file.status==="uncovered")context.setLineDash([2/k,2/k]);context.stroke();context.setLineDash([]);if(scenario.after&&file.status==="uncovered"){context.beginPath();context.moveTo(n.x-2,n.y-2);context.lineTo(n.x+2,n.y+2);context.moveTo(n.x-2,n.y+2);context.lineTo(n.x+2,n.y-2);context.strokeStyle="#321c28";context.stroke();}}
        if(scenario&&!scenario.after&&removed.has(n.id)){context.beginPath();context.moveTo(n.x-2,n.y);context.lineTo(n.x+2,n.y);context.strokeStyle="#351d2a";context.lineWidth=1.4;context.stroke();}
        if (isSelected) { context.beginPath(); context.arc(n.x, n.y, radius + 4, 0, Math.PI * 2); context.strokeStyle = "#fff"; context.lineWidth = 1 / k; context.stroke(); }
        if ((showLabels && (n.type === "Component" || (scenario&&file&&scenario.data.file_count<=12)) && active) || isSelected) {
          context.font = `${11 / Math.sqrt(k)}px system-ui`; context.textAlign = "center"; context.textBaseline = "top";
          const name=scenario&&n.id===scenario.data.component.id?"Component":scenario&&n.type==="File"?(n.label.split("/").pop()||n.label):n.label; const text = name.length > 30 ? name.slice(0, 28) + "…" : name;
          const measured = context.measureText(text).width;
          context.fillStyle = "#101119dc"; context.fillRect(n.x - measured / 2 - 5, n.y + radius + 7, measured + 10, 17 / Math.sqrt(k));
          context.fillStyle = "#d4d5df"; context.fillText(text, n.x, n.y + radius + 8);
        }
      }
      context.globalAlpha = 1;
    }
    function fit() {
      if (!nodes.length) return;
      const xs = nodes.map(n => n.x), ys = nodes.map(n => n.y), minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
      const rect = container.getBoundingClientRect();
      const k = Math.min((rect.width - 100) / Math.max(1, maxX - minX), (rect.height - 100) / Math.max(1, maxY - minY), state.current.simulation ? 3.2 : 1.6);
      camera.current = { x: -(minX + maxX) / 2 * k, y: -(minY + maxY) / 2 * k, k }; setZoom(Math.round(k * 100)); draw();
    }
    drawRef.current = draw; fitRef.current = fit;
    const observer = new ResizeObserver(() => { if (!el.width) fit(); else draw(); }); observer.observe(container); fit();
    const wheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = el.getBoundingClientRect(), before = camera.current.k;
      // Trackpad pinches emit small Ctrl+wheel deltas and need a stronger response.
      const sensitivity = event.ctrlKey ? .012 : .004;
      const unit = event.deltaMode === WheelEvent.DOM_DELTA_LINE ? 16 : event.deltaMode === WheelEvent.DOM_DELTA_PAGE ? rect.height : 1;
      const change = Math.max(-.6, Math.min(.6, -event.deltaY * unit * sensitivity));
      const next = Math.max(.15, Math.min(5, before * Math.exp(change)));
      const px = event.clientX - rect.left - rect.width / 2, py = event.clientY - rect.top - rect.height / 2;
      camera.current = { x: px - (px - camera.current.x) * next / before, y: py - (py - camera.current.y) * next / before, k: next };
      setZoom(Math.round(next * 100)); draw();
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => { observer.disconnect(); el.removeEventListener("wheel", wheel); simulation.stop(); };
  }, [data]);
  useEffect(() => { drawRef.current(); }, [selected, highlight, labels, simulation]);
  useEffect(() => { const node = world.current.nodes.find(n => n.id === focusId); if (node) { const k = Math.max(camera.current.k, 1.3); camera.current = { x: -node.x * k, y: -node.y * k, k }; setZoom(Math.round(k * 100)); drawRef.current(); } }, [focusId]);
  const dragging = useRef<{ x: number; y: number; moved: boolean; node?: Positioned } | null>(null);
  function hit(clientX: number, clientY: number) { const rect = canvas.current!.getBoundingClientRect(), { x, y, k } = camera.current; const px = (clientX - rect.left - rect.width / 2 - x) / k, py = (clientY - rect.top - rect.height / 2 - y) / k; let nearest: Positioned | undefined, distance = 13 / k; for (const n of world.current.nodes) { if(state.current.simulation?.after&&state.current.simulation.data.removed_ids.includes(n.id))continue; const d = Math.hypot(n.x - px, n.y - py); if (d < distance) { distance = d; nearest = n; } } return nearest; }
  function zoomBy(factor: number) { const next = Math.max(.15, Math.min(5, camera.current.k * factor)), ratio = next / camera.current.k; camera.current = { x: camera.current.x * ratio, y: camera.current.y * ratio, k: next }; setZoom(Math.round(next * 100)); drawRef.current(); }
  function download() { const output = document.createElement("canvas"); output.width = canvas.current!.width; output.height = canvas.current!.height; const ctx = output.getContext("2d")!; ctx.fillStyle = "#101119"; ctx.fillRect(0, 0, output.width, output.height); ctx.drawImage(canvas.current!, 0, 0); const link = document.createElement("a"); link.download = "repo-atlas-graph.png"; link.href = output.toDataURL(); link.click(); }
  return <div ref={host} className="graph-canvas">
    <canvas ref={canvas} aria-label="Interactive repository graph. Select nodes from the search list for keyboard navigation." onPointerDown={e => { canvas.current!.setPointerCapture(e.pointerId); dragging.current = { x: e.clientX, y: e.clientY, moved: false, node: hit(e.clientX, e.clientY) }; }} onPointerMove={e => { const drag = dragging.current; if (drag) { const dx = e.clientX - drag.x, dy = e.clientY - drag.y; if (Math.abs(dx) + Math.abs(dy) > 2) drag.moved = true; if (drag.node) { drag.node.x += dx / camera.current.k; drag.node.y += dy / camera.current.k; } else { camera.current.x += dx; camera.current.y += dy; } drag.x = e.clientX; drag.y = e.clientY; drawRef.current(); } else setHover(hit(e.clientX, e.clientY) || null); }} onPointerUp={e => { if (dragging.current && !dragging.current.moved) onSelect(hit(e.clientX, e.clientY)?.id || null); dragging.current = null; }} onPointerCancel={() => { dragging.current = null; }} onPointerLeave={() => setHover(null)} style={{ cursor: hover ? "pointer" : "grab" }} />
    <div className="canvas-caption"><span className="live-dot" />{simulation?simulation.data.component.name:"Repository topology"}<span className="subtle">{simulation?(simulation.after?"Without bus-factor developers":"Before removal"):"Force-directed layout"}</span></div>
    {hover && !dragging.current && <div className="node-tooltip"><span style={{ color: colors[hover.type] }}>{hover.type}</span>{hover.label}</div>}
    <div className="canvas-tools"><button aria-label="Zoom in" title="Zoom in" onClick={() => zoomBy(1.25)}><Plus size={17} /></button><span>{zoom}%</span><button aria-label="Zoom out" title="Zoom out" onClick={() => zoomBy(.8)}><Minus size={17} /></button><i /><button aria-label="Fit graph" title="Fit graph" onClick={() => fitRef.current()}><Scan size={17} /></button><button aria-label="Toggle component labels" title="Toggle labels" className={labels ? "active" : ""} onClick={() => setLabels(v => !v)}><Tag size={16} /></button><i /><button aria-label="Export graph image" title="Export PNG" onClick={download}><Download size={16} /></button></div>
    <div className="canvas-hint"><MousePointer2 size={13} /><span>Scroll to zoom · Drag to pan · Click to inspect</span></div>
    <svg className="minimap" viewBox="0 0 160 100" aria-hidden="true"><rect x="0" y="0" width="160" height="100" rx="7" fill="#151720" />{world.current.nodes.filter(n=>!simulation?.after||!simulation.data.removed_ids.includes(n.id)).map((n, i) => <circle key={i} cx={80 + n.x * .1} cy={50 + n.y * .1} r={n.type === "Component" ? 1.8 : .7} fill={colors[n.type]} opacity=".6" />)}<rect x="23" y="13" width="114" height="74" rx="3" fill="none" stroke="#777688" strokeWidth=".6" /></svg>
  </div>;
}
