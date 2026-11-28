import {VIEW_LIMITS} from './brain-model.mjs';
export const NEIGHBORHOOD_STEP = 24;

// Presentation over an already authorized returned graph. Undirected membership
// follows recorded endpoints; original edge direction/basis remains unchanged.
// Input caps precede derived allocations. This is not server traversal or paging.
export function neighborhoodGraph(graph, anchor, budget = NEIGHBORHOOD_STEP) {
  if (!graph || !Array.isArray(graph.nodes) || !Array.isArray(graph.edges) ||
      graph.nodes.length > VIEW_LIMITS.tableNodes || graph.edges.length > VIEW_LIMITS.tableEdges ||
      !Number.isInteger(budget) || budget < 1 || budget > VIEW_LIMITS.nodes) {
    throw new Error('Unsupported returned neighborhood.');
  }
  const ids = graph.nodes.map(n => n?.id);
  if (ids.some(id => typeof id !== 'string' || !id || id.length > 256) ||
      new Set(ids).size !== ids.length || !ids.includes(anchor) ||
      graph.edges.some(e => !e || !ids.includes(e.source) || !ids.includes(e.target))) {
    throw new Error('Unsupported returned neighborhood.');
  }
  const byId = new Map(graph.nodes.map(n => [n.id, n]));
  const adjacency = new Map(graph.nodes.map(n => [n.id, new Set()]));
  for (const edge of graph.edges) {
    adjacency.get(edge.source).add(edge.target);
    adjacency.get(edge.target).add(edge.source);
  }
  const queue = [anchor], seen = new Set(queue);
  for (let i = 0; i < queue.length; i++) {
    for (const id of [...adjacency.get(queue[i])].sort()) {
      if (!seen.has(id)) { seen.add(id); queue.push(id); }
    }
  }
  const nodes = queue.slice(0, budget).map(id => byId.get(id));
  const selected = new Set(nodes.map(n => n.id));
  const edges = graph.edges.filter(e => selected.has(e.source) && selected.has(e.target)).slice(0, VIEW_LIMITS.edges);
  return {...graph, nodes, edges, neighborhood: {
    reachable: queue.length,
    remaining: Math.max(0, queue.length - nodes.length),
    outside: graph.nodes.length - queue.length,
    omittedEdges: graph.edges.length - edges.length,
  }};
}
