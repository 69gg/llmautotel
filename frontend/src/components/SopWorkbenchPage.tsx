import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { api } from '../api';
import {
  autoLayoutGraph,
  createNode,
  defaultSopGraph,
  graphBounds,
  HEADER,
  inputAnchor,
  KIND_LABEL,
  newId,
  NODE_W,
  outputAnchor,
  PORT_ROW,
  SCRIPT_H,
  SOP_FIELDS,
  wirePath,
} from '../sopGraph';
import type { Settings, SopEdge, SopNode, SopNodeKind, SopPort, SopWorkbench, StoreInfo } from '../types';
import { Icon } from './Icon';

const PALETTE: { kind: SopNodeKind; title: string; hint: string; glyph: string }[] = [
  { kind: 'speak', title: '话术', hint: '说一句，继续下一步', glyph: '说' },
  { kind: 'branch', title: '分支', hint: '按客户回应分流', glyph: '分' },
  { kind: 'end', title: '结束', hint: '礼貌收线', glyph: '止' },
];

const KIND_STYLE: Record<SopNodeKind, { color: string; tint: string }> = {
  start: { color: '#4f7cf7', tint: '#eef3ff' },
  speak: { color: '#1f9d8b', tint: '#e9f8f4' },
  branch: { color: '#d98a2b', tint: '#fff5e6' },
  end: { color: '#d05c6b', tint: '#fdeef0' },
};

function cloneGraph(graph: SopWorkbench): SopWorkbench {
  return {
    nodes: graph.nodes.map(node => ({ ...node, outputs: node.outputs.map(port => ({ ...port })) })),
    edges: graph.edges.map(edge => ({ ...edge })),
  };
}

function previewText(text: string, limit = 38) {
  const clean = text.replace(/\s+/g, ' ').trim();
  return clean.length > limit ? `${clean.slice(0, limit)}…` : clean;
}

export function SopWorkbenchPage({ settings, onSave }: { settings: Settings; onSave: (value: Settings) => void }) {
  const [graph, setGraph] = useState<SopWorkbench>(() => (settings.sop?.nodes?.length ? settings.sop : defaultSopGraph()));
  const [knowledge, setKnowledge] = useState(settings.knowledge);
  const [goal, setGoal] = useState(settings.sales.goal);
  const [productInfo, setProductInfo] = useState(settings.sales.product_info);
  const [selectedId, setSelectedId] = useState<string | null>(() => (settings.sop?.nodes?.length ? settings.sop.nodes[0].id : 'start'));
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [pan, setPan] = useState({ x: 28, y: 28 });
  const [zoom, setZoom] = useState(1);
  const [linking, setLinking] = useState<{ source: string; port: string; x: number; y: number } | null>(null);
  const [tab, setTab] = useState<'node' | 'knowledge'>('node');
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [preview, setPreview] = useState('');
  const [busy, setBusy] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [historySize, setHistorySize] = useState(0);
  const [redoSize, setRedoSize] = useState(0);

  const canvasRef = useRef<HTMLDivElement>(null);
  const panRef = useRef(pan);
  const zoomRef = useRef(zoom);
  const dragRef = useRef<{ id: string; dx: number; dy: number } | null>(null);
  const movedRef = useRef(false);
  const dragSnapshotRef = useRef<SopWorkbench | null>(null);
  const panDragRef = useRef<{ x: number; y: number; startX: number; startY: number } | null>(null);
  const canvasMovedRef = useRef(false);
  const linkingRef = useRef(linking);
  const graphRef = useRef(graph);
  const selectedRef = useRef(selectedId);
  const selectedEdgeRef = useRef(selectedEdgeId);
  const historyRef = useRef<SopWorkbench[]>([]);
  const redoRef = useRef<SopWorkbench[]>([]);
  panRef.current = pan;
  zoomRef.current = zoom;
  linkingRef.current = linking;
  graphRef.current = graph;
  selectedRef.current = selectedId;
  selectedEdgeRef.current = selectedEdgeId;

  const selected = graph.nodes.find(node => node.id === selectedId) ?? null;
  const selectedEdge = graph.edges.find(edge => edge.id === selectedEdgeId) ?? null;
  const byId = new Map(graph.nodes.map(node => [node.id, node]));

  function toWorld(clientX: number, clientY: number) {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return { x: 0, y: 0 };
    return {
      x: (clientX - rect.left - panRef.current.x) / zoomRef.current,
      y: (clientY - rect.top - panRef.current.y) / zoomRef.current,
    };
  }

  function markDirty() {
    setDirty(true);
    setMessage('');
  }

  function pushHistory(snapshot?: SopWorkbench) {
    historyRef.current = [...historyRef.current.slice(-49), cloneGraph(snapshot ?? graphRef.current)];
    redoRef.current = [];
    setHistorySize(historyRef.current.length);
    setRedoSize(0);
  }

  function mutate(fn: (current: SopWorkbench) => SopWorkbench) {
    pushHistory();
    setGraph(current => fn(current));
    markDirty();
  }

  function undo() {
    const previous = historyRef.current.pop();
    if (!previous) return;
    redoRef.current = [...redoRef.current, cloneGraph(graphRef.current)];
    setGraph(previous);
    setSelectedId(null);
    setSelectedEdgeId(null);
    markDirty();
    setHistorySize(historyRef.current.length);
    setRedoSize(redoRef.current.length);
  }

  function redo() {
    const next = redoRef.current.pop();
    if (!next) return;
    historyRef.current = [...historyRef.current, cloneGraph(graphRef.current)];
    setGraph(next);
    setSelectedId(null);
    setSelectedEdgeId(null);
    markDirty();
    setHistorySize(historyRef.current.length);
    setRedoSize(redoRef.current.length);
  }

  function viewportCenter() {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return { x: 120, y: 120 };
    return {
      x: (rect.width / 2 - panRef.current.x) / zoomRef.current,
      y: (rect.height / 2 - panRef.current.y) / zoomRef.current,
    };
  }

  function fitGraph(target: SopWorkbench) {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return;
    const bounds = graphBounds(target);
    const padding = 56;
    const next = Math.min(
      1.2,
      Math.max(0.5, Math.min(
        (rect.width - padding * 2) / Math.max(bounds.width, 1),
        (rect.height - padding * 2) / Math.max(bounds.height, 1),
      )),
    );
    setZoom(next);
    setPan({
      x: (rect.width - bounds.width * next) / 2 - bounds.x * next,
      y: (rect.height - bounds.height * next) / 2 - bounds.y * next,
    });
  }

  function zoomTo(next: number) {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return;
    const old = zoomRef.current;
    const target = Math.min(1.6, Math.max(0.45, next));
    const cx = rect.width / 2;
    const cy = rect.height / 2;
    const worldX = (cx - panRef.current.x) / old;
    const worldY = (cy - panRef.current.y) / old;
    setZoom(target);
    setPan({ x: cx - worldX * target, y: cy - worldY * target });
  }

  function focusNode(node: SopNode) {
    const rect = canvasRef.current?.getBoundingClientRect();
    if (!rect) return;
    const next = 1;
    setZoom(next);
    setPan({
      x: rect.width / 2 - (node.x + NODE_W / 2) * next,
      y: rect.height / 2 - (node.y + 36) * next,
    });
  }

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const frame = requestAnimationFrame(() => fitGraph(graphRef.current));
    return () => cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const oldZoom = zoomRef.current;
      const next = Math.min(1.6, Math.max(0.45, oldZoom * (event.deltaY < 0 ? 1.08 : 0.92)));
      const cursorX = event.clientX - rect.left;
      const cursorY = event.clientY - rect.top;
      const worldX = (cursorX - panRef.current.x) / oldZoom;
      const worldY = (cursorY - panRef.current.y) / oldZoom;
      setZoom(next);
      setPan({ x: cursorX - worldX * next, y: cursorY - worldY * next });
    };
    canvas.addEventListener('wheel', onWheel, { passive: false });
    return () => canvas.removeEventListener('wheel', onWheel);
  }, []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing = target?.tagName === 'INPUT' || target?.tagName === 'TEXTAREA' || target?.tagName === 'SELECT';
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
        if (typing) return;
        event.preventDefault();
        if (event.shiftKey) redo();
        else undo();
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'y') {
        if (typing) return;
        event.preventDefault();
        redo();
        return;
      }
      if (event.key === 'Escape') {
        linkingRef.current = null;
        setLinking(null);
        setSelectedEdgeId(null);
        setSelectedId(null);
        return;
      }
      if (typing) return;
      if (event.key === 'Delete' || event.key === 'Backspace') {
        event.preventDefault();
        const edgeId = selectedEdgeRef.current;
        if (edgeId) {
          removeEdge(edgeId);
          return;
        }
        const id = selectedRef.current;
        if (!id) return;
        const node = graphRef.current.nodes.find(item => item.id === id);
        if (!node || node.kind === 'start') return;
        removeNode(id);
        return;
      }
      if (event.key.startsWith('Arrow')) {
        const id = selectedRef.current;
        if (!id) return;
        const node = graphRef.current.nodes.find(item => item.id === id);
        if (!node) return;
        event.preventDefault();
        const step = event.shiftKey ? 24 : 8;
        const dx = event.key === 'ArrowLeft' ? -step : event.key === 'ArrowRight' ? step : 0;
        const dy = event.key === 'ArrowUp' ? -step : event.key === 'ArrowDown' ? step : 0;
        updateNode(id, { x: Math.max(0, node.x + dx), y: Math.max(0, node.y + dy) });
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  function updateNode(id: string, patch: Partial<SopNode>) {
    setGraph(current => ({
      ...current,
      nodes: current.nodes.map(node => (node.id === id ? { ...node, ...patch } : node)),
    }));
    markDirty();
  }

  function removeNode(id: string) {
    mutate(current => ({
      nodes: current.nodes.filter(node => node.id !== id),
      edges: current.edges.filter(edge => edge.source !== id && edge.target !== id),
    }));
    setSelectedId(current => (current === id ? null : current));
  }

  function removeEdge(id: string) {
    mutate(current => ({ ...current, edges: current.edges.filter(edge => edge.id !== id) }));
    setSelectedEdgeId(current => (current === id ? null : current));
  }

  function addNode(kind: SopNodeKind) {
    const center = viewportCenter();
    const offset = (graph.nodes.length % 6) * 22;
    const created = createNode(
      kind,
      Math.max(0, Math.round(center.x - NODE_W / 2 + offset)),
      Math.max(0, Math.round(center.y - 70 + offset)),
    );
    mutate(current => ({ ...current, nodes: [...current.nodes, created] }));
    setSelectedId(created.id);
    setSelectedEdgeId(null);
    setTab('node');
  }

  function duplicateNode(source: SopNode | null = selected) {
    if (!source) return;
    const created: SopNode = {
      ...source,
      id: newId(),
      x: source.x + 28,
      y: source.y + 28,
      title: `${source.title || KIND_LABEL[source.kind]} 副本`,
      outputs: source.outputs.map((port: SopPort) => ({ ...port, id: newId() })),
    };
    mutate(current => ({ ...current, nodes: [...current.nodes, created] }));
    setSelectedId(created.id);
    setSelectedEdgeId(null);
  }

  function connect(source: string, port: string, target: string) {
    if (!target || target === source) return;
    mutate(current => ({
      ...current,
      edges: [
        ...current.edges.filter(edge => !(edge.source === source && edge.source_port === port)),
        { id: newId(), source, source_port: port, target } as SopEdge,
      ],
    }));
  }

  function onCanvasPointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    const target = event.target as HTMLElement;
    if (target.closest('.sop-node, .port, button, a, .wire-hit')) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    panDragRef.current = {
      x: event.clientX - pan.x,
      y: event.clientY - pan.y,
      startX: event.clientX,
      startY: event.clientY,
    };
    canvasMovedRef.current = false;
  }

  function onCanvasPointerMove(event: ReactPointerEvent<HTMLDivElement>) {
    if (!panDragRef.current) return;
    if (Math.abs(event.clientX - panDragRef.current.startX) + Math.abs(event.clientY - panDragRef.current.startY) > 3) {
      canvasMovedRef.current = true;
    }
    setPan({ x: event.clientX - panDragRef.current.x, y: event.clientY - panDragRef.current.y });
  }

  function onCanvasPointerUp() {
    if (panDragRef.current && !canvasMovedRef.current) {
      setSelectedId(null);
      setSelectedEdgeId(null);
    }
    panDragRef.current = null;
  }

  function onNodePointerDown(event: ReactPointerEvent<HTMLElement>, id: string) {
    if ((event.target as HTMLElement).closest('.port, .node-actions')) return;
    event.stopPropagation();
    event.currentTarget.setPointerCapture(event.pointerId);
    const world = toWorld(event.clientX, event.clientY);
    const node = graph.nodes.find(item => item.id === id);
    if (!node) return;
    dragRef.current = { id, dx: world.x - node.x, dy: world.y - node.y };
    dragSnapshotRef.current = cloneGraph(graphRef.current);
    movedRef.current = false;
    setSelectedId(id);
    setSelectedEdgeId(null);
    setTab('node');
  }

  function onNodePointerMove(event: ReactPointerEvent<HTMLElement>) {
    if (!dragRef.current) return;
    movedRef.current = true;
    const world = toWorld(event.clientX, event.clientY);
    const { id, dx, dy } = dragRef.current;
    setGraph(current => ({
      ...current,
      nodes: current.nodes.map(node => (node.id === id
        ? { ...node, x: Math.max(0, Math.round((world.x - dx) / 8) * 8), y: Math.max(0, Math.round((world.y - dy) / 8) * 8) }
        : node)),
    }));
  }

  function onNodePointerUp() {
    if (dragRef.current && movedRef.current) {
      if (dragSnapshotRef.current) pushHistory(dragSnapshotRef.current);
      markDirty();
    }
    dragRef.current = null;
    dragSnapshotRef.current = null;
    movedRef.current = false;
  }

  function onPortPointerDown(event: ReactPointerEvent<HTMLButtonElement>, source: string, port: string) {
    event.stopPropagation();
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    const world = toWorld(event.clientX, event.clientY);
    const next = { source, port, x: world.x, y: world.y };
    linkingRef.current = next;
    setLinking(next);
    setSelectedEdgeId(null);
  }

  function onPortPointerMove(event: ReactPointerEvent<HTMLButtonElement>) {
    if (!linkingRef.current) return;
    const world = toWorld(event.clientX, event.clientY);
    const next = { ...linkingRef.current, x: world.x, y: world.y };
    linkingRef.current = next;
    setLinking(next);
  }

  function onPortPointerUp(event: ReactPointerEvent<HTMLButtonElement>) {
    const current = linkingRef.current;
    linkingRef.current = null;
    const hit = document.elementFromPoint(event.clientX, event.clientY)?.closest<HTMLElement>('[data-node-input]');
    const target = hit?.dataset.nodeInput ?? '';
    setLinking(null);
    if (!current || !target) return;
    connect(current.source, current.port, target);
  }

  function updateStore(key: keyof StoreInfo, value: string) {
    setKnowledge(current => ({ ...current, store: { ...current.store, [key]: value } }));
    markDirty();
  }

  function tidyLayout() {
    const next = autoLayoutGraph(graphRef.current);
    pushHistory();
    setGraph(next);
    markDirty();
    fitGraph(next);
  }

  function resetGraph() {
    const confirm = typeof window !== 'undefined' ? window.confirm : undefined;
    if (dirty && confirm && !confirm('载入示例流程会覆盖当前画布，继续吗？')) return;
    pushHistory();
    const next = defaultSopGraph();
    setGraph(next);
    setSelectedId('start');
    setSelectedEdgeId(null);
    setPreview('');
    setDirty(true);
    setMessage('');
    fitGraph(next);
  }

  async function uploadFile(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    setBusy(true);
    setError('');
    try {
      const saved = await api.uploadBrochure(file);
      setKnowledge(current => ({ ...current, brochures: saved.knowledge.brochures ?? [] }));
      onSave(saved);
      setMessage(`已上传销售册「${file.name}」。和流程图一起点「上传到服务器」后，通话才会引用最新门店资料。`);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '销售册上传失败。');
    } finally {
      setBusy(false);
    }
  }

  async function removeBrochure(id: string) {
    setBusy(true);
    setError('');
    try {
      const saved = await api.deleteBrochure(id);
      setKnowledge(current => ({ ...current, brochures: saved.knowledge.brochures ?? [] }));
      onSave(saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '删除销售册失败。');
    } finally {
      setBusy(false);
    }
  }

  async function previewFlow() {
    setBusy(true);
    setError('');
    try {
      const result = await api.previewSop(graph);
      setPreview(result.instructions);
      setMessage(result.opening ? '已生成预览。上传后，开场白会使用开场节点的话术。' : '已生成预览。');
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '预览失败。');
    } finally {
      setBusy(false);
    }
  }

  async function publish() {
    setBusy(true);
    setError('');
    try {
      const saved = await api.publishSop({
        sop: graph,
        knowledge: { ...knowledge, brochures: knowledge.brochures ?? [] },
        goal,
        product_info: productInfo,
      });
      setDirty(false);
      setPreview(saved.sales.instructions);
      setMessage('已上传到服务器。下一通销售通话会按这张流程图执行。');
      onSave(saved);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '上传失败，请重试。');
    } finally {
      setBusy(false);
    }
  }

  async function copyPreview() {
    try {
      await navigator.clipboard.writeText(preview);
      setMessage('已复制话术预览。');
    } catch {
      setError('复制失败，请手动选择文本。');
    }
  }

  const linkSource = linking ? byId.get(linking.source) : undefined;
  const nodeCount = graph.nodes.length;
  const edgeCount = graph.edges.length;

  return <div className="workbench">
    <header className="wb-header">
      <div className="wb-title">
        <span className="wb-mark"><Icon name="nodes" size={18} /></span>
        <div>
          <p className="eyebrow">SOP 工作台</p>
          <h1>搭建销售流程</h1>
          <p className="wb-sub">拖出节点、连线分支；上传后，下一通销售通话按这张图执行。</p>
        </div>
      </div>
      <label className="field wb-goal"><span>销售目标</span><input aria-label="销售目标" value={goal} onChange={event => { setGoal(event.target.value); markDirty(); }} placeholder="例如：了解购车需求，争取加微信或到店" /></label>
      <div className="wb-actions">
        <span className={`wb-state ${dirty ? 'dirty' : 'saved'}`}>{dirty ? '有未上传更改' : '已与服务器同步'}</span>
        <button type="button" className="button secondary" onClick={resetGraph}>载入经销商 SOP</button>
        <button type="button" className="button secondary" disabled={busy} onClick={() => void previewFlow()}>预览话术</button>
        <button type="button" className="button primary" disabled={busy} onClick={() => void publish()}><Icon name="arrow" size={16} />{busy ? '处理中…' : '上传到服务器'}</button>
      </div>
    </header>

    <div className="wb-body">
      <aside className="wb-left" aria-label="节点与提示">
        <section className="wb-panel">
          <h2>添加节点</h2>
          <div className="wb-palette">
            {PALETTE.map(item => <button key={item.kind} type="button" className="palette-item" onClick={() => addNode(item.kind)}>
              <span className="palette-glyph" style={{ background: KIND_STYLE[item.kind].tint, color: KIND_STYLE[item.kind].color }}>{item.glyph}</span>
              <span className="palette-text"><strong>{item.title}</strong><small>{item.hint}</small></span>
              <span className="palette-plus">+</span>
            </button>)}
          </div>
        </section>
        <section className="wb-panel wb-help">
          <h2>操作提示</h2>
          <ul>
            <li>滚轮缩放，拖空白平移</li>
            <li>从节点右侧圆点拖到目标节点左侧</li>
            <li>双击节点聚焦，Delete 删除</li>
            <li>Ctrl / ⌘ + Z 撤销，Shift 重做</li>
          </ul>
        </section>
        <div className="wb-stats">{nodeCount} 个节点 · {edgeCount} 条连线</div>
      </aside>

      <section className="wb-canvas-wrap">
        <div
          className={`sop-canvas ${linking ? 'is-linking' : ''}`}
          ref={canvasRef}
          onPointerDown={onCanvasPointerDown}
          onPointerMove={onCanvasPointerMove}
          onPointerUp={onCanvasPointerUp}
        >
          <div className="sop-world" style={{ transform: `translate(${pan.x}px, ${pan.y}px) scale(${zoom})` }}>
            <svg className="sop-wires" aria-hidden="true">
              {graph.edges.map(edge => {
                const source = byId.get(edge.source);
                const target = byId.get(edge.target);
                if (!source || !target) return null;
                const d = wirePath(outputAnchor(source, edge.source_port), inputAnchor(target));
                const active = selectedEdgeId === edge.id;
                return <g key={edge.id} className={active ? 'selected' : undefined}>
                  <path className="wire" d={d} stroke={KIND_STYLE[source.kind].color} />
                  <path className="wire-hit" d={d} onClick={() => { setSelectedEdgeId(edge.id); setSelectedId(null); }} onPointerDown={event => event.stopPropagation()} />
                </g>;
              })}
              {linking && linkSource ? <path className="draft" d={wirePath(outputAnchor(linkSource, linking.port), linking)} /> : null}
            </svg>
            {graph.nodes.map(node => {
              const style = KIND_STYLE[node.kind];
              return <article
                key={node.id}
                className={`sop-node kind-${node.kind} ${selectedId === node.id ? 'selected' : ''}`}
                style={{ left: node.x, top: node.y, minHeight: HEADER + SCRIPT_H + Math.max(1, node.outputs.length) * PORT_ROW, '--node-color': style.color, '--node-tint': style.tint } as CSSProperties}
                onPointerDown={event => onNodePointerDown(event, node.id)}
                onPointerMove={onNodePointerMove}
                onPointerUp={onNodePointerUp}
                onDoubleClick={event => { event.stopPropagation(); focusNode(node); }}
              >
                {node.kind !== 'start' && <span className="port in" data-node-input={node.id} style={{ top: HEADER / 2 - 7 }} />}
                <header>
                  <span className="node-glyph" style={{ background: style.color }}>{KIND_LABEL[node.kind].slice(0, 1)}</span>
                  <small>{KIND_LABEL[node.kind]}</small>
                  <strong title={node.title}>{node.title || '未命名'}</strong>
                  <span className="node-actions">
                    <button type="button" aria-label={`复制节点 ${node.title || KIND_LABEL[node.kind]}`} title="复制节点" onPointerDown={event => event.stopPropagation()} onClick={() => duplicateNode(node)}>⧉</button>
                    {node.kind !== 'start' && <button type="button" aria-label={`删除节点 ${node.title || KIND_LABEL[node.kind]}`} title="删除节点" onPointerDown={event => event.stopPropagation()} onClick={() => removeNode(node.id)}>×</button>}
                  </span>
                </header>
                <p className="sop-script">{node.script ? previewText(node.script) : node.kind === 'branch' ? '按下面的分支继续' : '尚未填写话术'}</p>
                {node.outputs.map((port, index) => <div className="sop-port-row" key={port.id} style={{ top: HEADER + SCRIPT_H + index * PORT_ROW }}>
                  <span>{port.label || '下一步'}</span>
                  <button type="button" className="port out" aria-label={`${node.title || '节点'} 的${port.label || '下一步'}出口`} style={{ top: 6, background: style.color, boxShadow: `0 0 0 1.5px ${style.color}` }} onPointerDown={event => onPortPointerDown(event, node.id, port.id)} onPointerMove={onPortPointerMove} onPointerUp={onPortPointerUp} />
                </div>)}
              </article>;
            })}
            {nodeCount === 0 && <div className="wb-empty">从左侧「添加节点」开始，或在右上角载入示例流程。</div>}
          </div>
          <div className="wb-canvas-hint">拖动画布平移 · 滚轮缩放 · 双击节点聚焦 · 点选连线后 Delete 删除</div>
          <div className="wb-zoom" aria-label="画布工具栏">
            <button type="button" aria-label="缩小" onClick={() => zoomTo(zoom / 1.15)}>−</button>
            <span className="zoom-value">{Math.round(zoom * 100)}%</span>
            <button type="button" aria-label="放大" onClick={() => zoomTo(zoom * 1.15)}>+</button>
            <span className="wb-zoom-divider" />
            <button type="button" aria-label="适应画布" onClick={() => fitGraph(graphRef.current)}>适应</button>
            <button type="button" aria-label="整理布局" onClick={tidyLayout}>整理</button>
            <span className="wb-zoom-divider" />
            <button type="button" aria-label="撤销" disabled={historySize === 0} onClick={undo}>↶</button>
            <button type="button" aria-label="重做" disabled={redoSize === 0} onClick={redo}>↷</button>
          </div>
        </div>
      </section>

      <aside className="wb-right">
        <div className="workbench-tabs" role="tablist">
          <button type="button" role="tab" aria-selected={tab === 'node'} className={tab === 'node' ? 'selected' : ''} onClick={() => setTab('node')}>节点</button>
          <button type="button" role="tab" aria-selected={tab === 'knowledge'} className={tab === 'knowledge' ? 'selected' : ''} onClick={() => setTab('knowledge')}>知识库</button>
        </div>
        {tab === 'node' ? <div className="workbench-panel">
          {selectedEdge ? <div className="wb-card">
            <div className="wb-node-head">
              <span className="wb-kind" style={{ background: KIND_STYLE[byId.get(selectedEdge.source)?.kind ?? 'speak'].color }}>连线</span>
              <strong>{byId.get(selectedEdge.source)?.title || '节点'} → {byId.get(selectedEdge.target)?.title || '节点'}</strong>
              <button type="button" className="text-button" onClick={() => removeEdge(selectedEdge.id)}>删除</button>
            </div>
            <p className="subtle">从「{byId.get(selectedEdge.source)?.outputs.find(port => port.id === selectedEdge.source_port)?.label || '下一步'}」分支流向「{byId.get(selectedEdge.target)?.title || '节点'}」。按 Delete 也可以删除选中的连线。</p>
          </div> : selected ? <>
            <div className="wb-node-head">
              <span className="wb-kind" style={{ background: KIND_STYLE[selected.kind].color }}>{KIND_LABEL[selected.kind]}</span>
              <strong>{selected.title || '未命名'}</strong>
              <button type="button" className="text-button" onClick={() => duplicateNode()}>复制</button>
              {selected.kind !== 'start' && <button type="button" className="text-button" onClick={() => removeNode(selected.id)}>删除</button>}
            </div>
            <label className="field"><span>节点标题</span><input aria-label="节点标题" value={selected.title} onChange={event => updateNode(selected.id, { title: event.target.value })} /></label>
            <label className="field"><span>参考话术<em>{selected.script.length} 字</em></span><textarea aria-label="参考话术" rows={6} value={selected.script} onChange={event => updateNode(selected.id, { script: event.target.value })} placeholder="电话里要说的话。金额和地址用资料里的事实。" /></label>
            {selected.kind !== 'branch' && selected.kind !== 'end' && <label className="field"><span>本步要确认</span><select aria-label="本步要确认" value={selected.field} onChange={event => updateNode(selected.id, { field: event.target.value })}>{SOP_FIELDS.map(field => <option key={field.id || 'none'} value={field.id}>{field.label}</option>)}</select></label>}
            {selected.kind === 'branch' && <div className="field"><span>分支</span>{selected.outputs.map(port => <div className="branch-edit" key={port.id}><input aria-label={`分支 ${port.label || port.id}`} value={port.label} onChange={event => updateNode(selected.id, { outputs: selected.outputs.map(item => item.id === port.id ? { ...item, label: event.target.value } : item) })} />{selected.outputs.length > 1 && <button type="button" className="text-button" aria-label={`删除分支 ${port.label || port.id}`} onClick={() => { updateNode(selected.id, { outputs: selected.outputs.filter(item => item.id !== port.id) }); mutate(current => ({ ...current, edges: current.edges.filter(edge => !(edge.source === selected.id && edge.source_port === port.id)) })); }}>删除</button>}</div>)}{selected.outputs.length < 8 && <button type="button" className="text-button" onClick={() => updateNode(selected.id, { outputs: [...selected.outputs, { id: newId(), label: '新分支' }] })}>+ 添加分支</button>}</div>}
            {preview && <div className="wb-preview">
              <div className="wb-preview-head"><span>话术预览</span><button type="button" className="text-button" onClick={() => void copyPreview()}>复制</button></div>
              <pre className="sop-preview">{preview}</pre>
            </div>}
          </> : <div className="wb-empty-panel">
            <span className="wb-empty-symbol"><Icon name="nodes" size={22} /></span>
            <strong>选择一个节点</strong>
            <p>在画布上点选节点，编辑要说的话、要确认的信息和分支；点选连线可以删除连接。</p>
            {preview && <div className="wb-preview"><div className="wb-preview-head"><span>话术预览</span><button type="button" className="text-button" onClick={() => void copyPreview()}>复制</button></div><pre className="sop-preview">{preview}</pre></div>}
          </div>}
        </div> : <div className="workbench-panel">
          <p className="subtle">门店资料和产品销售册会跟流程图一起提供给通话。车型、促销和金融政策仍在「知识库」页维护。</p>
          <div className="wb-card">
            <h3>门店信息</h3>
            <div className="wb-field-grid">
              <label className="field"><span>经销商名称</span><input aria-label="经销商名称" value={knowledge.store.dealer_name} onChange={event => updateStore('dealer_name', event.target.value)} /></label>
              <label className="field"><span>品牌</span><input aria-label="品牌" value={knowledge.store.brand} onChange={event => updateStore('brand', event.target.value)} /></label>
              <label className="field"><span>门店名称</span><input aria-label="门店名称" value={knowledge.store.store_name} onChange={event => updateStore('store_name', event.target.value)} /></label>
              <label className="field"><span>导航关键词</span><input aria-label="导航关键词" value={knowledge.store.navigation_keyword} onChange={event => updateStore('navigation_keyword', event.target.value)} /></label>
            </div>
            <label className="field"><span>门店地址</span><input aria-label="门店地址" value={knowledge.store.address} onChange={event => updateStore('address', event.target.value)} /></label>
          </div>
          <div className="wb-card">
            <h3>产品资料与销售册</h3>
            <label className="field"><span>产品资料</span><textarea aria-label="产品资料" rows={4} value={productInfo} onChange={event => { setProductInfo(event.target.value); markDirty(); }} placeholder="留空时，上传的销售册摘录会当作产品资料。" /></label>
            <label className="field"><span>产品销售册</span><input aria-label="上传产品销售册" type="file" accept=".txt,.md,.markdown,.csv,.docx,.pdf,text/plain" onChange={event => void uploadFile(event)} disabled={busy} /><small>支持 txt、md、docx，以及带文字层的 pdf。扫描件请先另存成 Word 或文本。</small></label>
            <ul className="brochure-list">
              {(knowledge.brochures ?? []).map(brochure => <li key={brochure.id}><span>{brochure.filename}<small>{brochure.text.length} 字</small></span><button type="button" className="text-button" aria-label={`删除销售册 ${brochure.filename}`} onClick={() => void removeBrochure(brochure.id)}>删除</button></li>)}
            </ul>
            {(knowledge.brochures ?? []).length === 0 && <p className="subtle">还没有销售册。</p>}
          </div>
        </div>}
        <div className="workbench-status" aria-live="polite">
          {error ? <p className="error-message" role="alert">{error}</p> : message ? <p className="success-message"><Icon name="check" size={14} />{message}</p> : <p className="subtle"><span className={`wb-status-dot ${dirty ? 'dirty' : ''}`} />{dirty ? '有尚未上传的更改' : '上传后，下一通销售通话生效'}</p>}
        </div>
      </aside>
    </div>
  </div>;
}
