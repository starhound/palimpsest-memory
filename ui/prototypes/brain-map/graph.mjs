// Synthetic review fixture. No engine, telemetry or network dependency.
export function fixture() {
  const nodes = [
    ['m1', 'memory', 'Prefer quiet mornings', 'current'],
    ['m2', 'memory', 'Review plans on Friday', 'current'],
    ['m3', 'memory', 'Earlier meeting preference', 'stale'],
    ['m4', 'memory', 'Travel preference needs review', 'conflicted'],
    ['m5', 'memory', 'Unverified project note', 'unverified'],
    ['e1', 'entity', 'Weekly routine', 'recorded'],
    ['e2', 'entity', 'Example project', 'recorded'],
    ['c1', 'citation', 'Synthetic turn A', 'recorded'],
    ['c2', 'citation', 'Synthetic turn B', 'recorded'],
    ['b1', 'bsc', 'Experimental BSC representation', 'educational'],
  ].map(([id, type, label, state]) => ({id, type, label, state}));
  const edges = [
    ['m1', 'c1', 'cites'], ['m2', 'c2', 'cites'],
    ['m1', 'e1', 'mentions'], ['m2', 'e1', 'mentions'],
    ['m3', 'e1', 'mentions'], ['m4', 'e2', 'mentions'],
    ['m5', 'e2', 'mentions'], ['m1', 'b1', 'illustrates'],
  ].map(([source, target, kind]) => ({source, target, kind, evidence: 'authored-fixture'}));
  return {mode: 'synthetic-fixture', nodes, edges};
}

// Fixed work: ten authored nodes, 160 relaxation steps; geometry is not evidence.
export function layout(graph, seed = 29) {
  let state = seed >>> 0;
  const random = () => ((state = (1664525 * state + 1013904223) >>> 0) / 4294967296);
  const nodes = graph.nodes.map(n => ({...n, x: 100 + random() * 800, y: 100 + random() * 500}));
  const byId = new Map(nodes.map(n => [n.id, n]));
  for (let step = 0; step < 160; step++) {
    const forces = new Map(nodes.map(n => [n.id, {x: (500-n.x)*0.004, y: (350-n.y)*0.004}]));
    for (let i = 0; i < nodes.length; i++) {
      for (let j = i+1; j < nodes.length; j++) {
        const a=nodes[i], b=nodes[j], dx=a.x-b.x, dy=a.y-b.y;
        const d2=Math.max(dx*dx+dy*dy, 100), d=Math.sqrt(d2), f=4200/d2;
        forces.get(a.id).x += dx/d*f; forces.get(a.id).y += dy/d*f;
        forces.get(b.id).x -= dx/d*f; forces.get(b.id).y -= dy/d*f;
      }
    }
    for (const edge of graph.edges) {
      const a=byId.get(edge.source), b=byId.get(edge.target), dx=b.x-a.x, dy=b.y-a.y;
      const d=Math.max(Math.hypot(dx,dy),1), f=(d-170)*0.018;
      forces.get(a.id).x += dx/d*f; forces.get(a.id).y += dy/d*f;
      forces.get(b.id).x -= dx/d*f; forces.get(b.id).y -= dy/d*f;
    }
    for (const n of nodes) {
      n.x=Math.max(40,Math.min(960,n.x+forces.get(n.id).x));
      n.y=Math.max(40,Math.min(660,n.y+forces.get(n.id).y));
    }
  }
  return nodes;
}
