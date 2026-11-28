import {TYPE_LABELS} from './brain-model.mjs';

export const CLUSTER_FIELDS = Object.freeze({
  type: 'Node type',
  status: 'Memory status',
  provenance_status: 'Provenance status',
  stale_status: 'Freshness status',
  conflict_status: 'Conflict status',
});
export const CLUSTER_EXPANSION_STEP = 12;
export const CLUSTER_EXPANSION_LIMIT = 48;

// Membership is an exact partition of the currently filtered authorized
// response. Group labels organize presentation; they do not merge evidence.
export function metadataClusters(nodes, field) {
  if (!CLUSTER_FIELDS[field] || !Array.isArray(nodes)) return [];
  const groups = new Map();
  for (const node of nodes) {
    if (!node || typeof node.id !== 'string' || typeof node.type !== 'string') continue;
    const raw = field === 'type' ? node.type : node.lifecycle?.[field];
    const explicitNoConflict = field === 'conflict_status' && node.lifecycle &&
      Object.hasOwn(node.lifecycle, field) && raw === null;
    const missing = !explicitNoConflict && (raw === undefined || raw === null || raw === '');
    const value = missing ? null : explicitNoConflict ? 'none' :
      field === 'type' || typeof raw === 'string' && raw.length <= 160 ? raw : 'Unsupported metadata';
    const key = JSON.stringify([field, field === 'type' ? null : node.type, value]);
    let group = groups.get(key);
    if (!group) {
      const kind = TYPE_LABELS[node.type] || node.type;
      const label = field === 'type' ? kind :
        `${kind} · ${CLUSTER_FIELDS[field].toLocaleLowerCase()}: ${missing ? 'Not reported' : value}`;
      group = {id: key, field, label, nodeType: node.type, value, memberIds: []};
      groups.set(key, group);
    }
    group.memberIds.push(node.id);
  }
  return [...groups.values()]
    .map(group => ({...group, memberIds: group.memberIds.sort(), count: group.memberIds.length}))
    .sort((a, b) => a.label.localeCompare(b.label) || a.id.localeCompare(b.id));
}

export function clusterVisibleMembers(group, requested = CLUSTER_EXPANSION_STEP) {
  if (!group || !Array.isArray(group.memberIds)) return [];
  const count = Number.isFinite(requested) ? Math.max(0, Math.min(CLUSTER_EXPANSION_LIMIT, Math.floor(requested))) : 0;
  return group.memberIds.slice(0, count);
}
