export const ATLAS_EXPORT_LIMITS = Object.freeze({
  width: 1200,
  height: 900,
  points: 40,
  edges: 60,
  bytes: 2 * 1024 * 1024,
});

const TYPE_LABELS = Object.freeze({
  memory: 'Memory', entity: 'Entity', citation: 'Provenance',
  source: 'Source', document: 'Document', repository: 'Repository',
});

// Export labels are deliberately synthetic: atlas labels may contain record text.
export function createAtlasExportPlan(nodes, edges, scope) {
  const unique = new Map();
  for (const node of Array.isArray(nodes) ? nodes : []) {
    if (!node || typeof node.id !== 'string' || !node.id || !Number.isFinite(node.x) || !Number.isFinite(node.y) || !Number.isFinite(node.z)) continue;
    if (!unique.has(node.id)) unique.set(node.id, node);
  }
  const points = [...unique.values()].sort((a, b) => String(a.type).localeCompare(String(b.type)) || a.id.localeCompare(b.id)).slice(0, ATLAS_EXPORT_LIMITS.points);
  const counts = new Map();
  const labeledPoints = points.map((node, index) => {
    const type = TYPE_LABELS[node.type] || 'Point';
    const ordinal = (counts.get(type) || 0) + 1;
    counts.set(type, ordinal);
    return Object.freeze({ id: node.id, type: node.type, label: `${type} ${ordinal}`, x: node.x, y: node.y, z: node.z, index });
  });
  const ids = new Set(labeledPoints.map(point => point.id));
  const seenEdges = new Set();
  const storedEdges = [];
  for (const edge of Array.isArray(edges) ? edges : []) {
    if (!edge || !ids.has(edge.source) || !ids.has(edge.target) || edge.basis !== 'recorded') continue;
    const key = `${edge.source}\u0000${edge.target}\u0000${edge.relation || ''}`;
    if (seenEdges.has(key)) continue;
    seenEdges.add(key);
    storedEdges.push(Object.freeze({ source: edge.source, target: edge.target }));
    if (storedEdges.length >= ATLAS_EXPORT_LIMITS.edges) break;
  }
  const safeScope = scope && typeof scope.namespace === 'string' && typeof scope.workspace === 'string'
    ? `${scope.namespace.slice(0, 80)} / ${scope.workspace.slice(0, 80)}`
    : 'Current authorized scope';
  return Object.freeze({
    points: Object.freeze(labeledPoints),
    edges: Object.freeze(storedEdges),
    scope: safeScope,
    width: ATLAS_EXPORT_LIMITS.width,
    height: ATLAS_EXPORT_LIMITS.height,
    omittedPoints: Math.max(0, unique.size - labeledPoints.length),
  });
}

export function exportPlanSummary(plan) {
  return Object.freeze({
    pointCount: plan.points.length,
    labels: Object.freeze(plan.points.map(point => point.label)),
    storedEdgeCount: plan.edges.length,
    scope: plan.scope,
    width: plan.width,
    height: plan.height,
    omittedPoints: plan.omittedPoints,
  });
}

export function renderAtlasExport(canvas, plan, project, palette = 'default') {
  if (!canvas || !plan || plan.points.length > ATLAS_EXPORT_LIMITS.points || plan.edges.length > ATLAS_EXPORT_LIMITS.edges) throw new Error('Export preview exceeded its point or edge limit');
  canvas.width = ATLAS_EXPORT_LIMITS.width;
  canvas.height = ATLAS_EXPORT_LIMITS.height;
  const context = canvas.getContext('2d');
  if (!context) throw new Error('Export canvas is unavailable');
  context.fillStyle = '#101820';
  context.fillRect(0, 0, canvas.width, canvas.height);
  const projected = new Map(plan.points.map(point => [point.id, project(point)]));
  context.strokeStyle = '#6b8792';
  context.lineWidth = 1.25;
  context.globalAlpha = .65;
  context.beginPath();
  for (const edge of plan.edges) {
    const from = projected.get(edge.source), to = projected.get(edge.target);
    if (!from || !to) continue;
    context.moveTo(from.x, from.y);
    context.lineTo(to.x, to.y);
  }
  context.stroke();
  context.globalAlpha = 1;
  const groups = new Map();
  for (const point of plan.points) {
    const p = projected.get(point.id);
    if (!p || !Number.isFinite(p.x) || !Number.isFinite(p.y)) continue;
    const type = point.type === 'memory' ? 'memory' : point.type === 'entity' ? 'entity' : 'other';
    const color = palette === 'blue-orange'
      ? type === 'memory' ? '#ed9b62' : type === 'entity' ? '#73b9ea' : '#b6c3cb'
      : type === 'memory' ? '#65d9ba' : type === 'entity' ? '#b499ef' : '#c3cdd2';
    context.fillStyle = color;
    context.beginPath();
    context.arc(p.x, p.y, type === 'memory' ? 7 : 5, 0, Math.PI * 2);
    context.fill();
    if (!groups.has(type)) groups.set(type, []);
    groups.get(type).push({ point, p });
  }
  context.font = '14px Inter, system-ui, sans-serif';
  context.textBaseline = 'middle';
  for (const rows of groups.values()) for (const { point, p } of rows) {
    context.fillStyle = '#e3edf0';
    context.fillText(point.label, p.x + 10, p.y);
  }
  return canvas;
}
