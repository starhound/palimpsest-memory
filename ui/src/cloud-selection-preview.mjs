const MAX_ITEM_BYTES = 8_000_000;

const SUPPORTED_MIME_TYPES = new Set([
  'text/plain',
  'text/markdown',
  'text/x-markdown',
  'text/csv',
  'application/json',
  'text/html',
  'application/xhtml+xml',
  'application/pdf',
  'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
]);

export function addCloudSelection(basket, incoming) {
  if (!incoming || typeof incoming.selection_id !== 'string' || !incoming.selection_id) {
    return { basket, outcome: 'invalid' };
  }
  if (basket.some(item => item.selection_id === incoming.selection_id)) {
    return { basket, outcome: 'already_selected' };
  }
  const ancestors = new Set(Array.isArray(incoming.ancestor_selection_ids) ? incoming.ancestor_selection_ids : []);
  const coveredBy = basket.find(item => item.kind === 'folder' && ancestors.has(item.selection_id));
  if (coveredBy) return { basket, outcome: 'covered_by_parent', parent: coveredBy.label };

  if (incoming.kind === 'folder') {
    const descendants = basket.filter(item =>
      Array.isArray(item.ancestor_selection_ids) && item.ancestor_selection_ids.includes(incoming.selection_id));
    const next = basket.filter(item => !descendants.includes(item));
    return {
      basket: [...next, incoming],
      outcome: descendants.length ? 'parent_replaced_children' : 'added',
      replaced: descendants.length,
    };
  }
  return { basket: [...basket, incoming], outcome: 'added' };
}

export function previewCloudSelections(basket, enumerationComplete = true) {
  const result = {
    selected_count: basket.length,
    file_count: 0,
    folder_scope_count: 0,
    supported_count: 0,
    unsupported_count: 0,
    too_large_count: 0,
    unknown_count: 0,
    descendants_not_enumerated_count: 0,
    complete: enumerationComplete === true,
  };
  for (const item of basket) {
    if (item.kind === 'folder') {
      result.folder_scope_count += 1;
      result.descendants_not_enumerated_count += 1;
      result.complete = false;
      continue;
    }
    result.file_count += 1;
    const mime = typeof item.mime_type === 'string' ? item.mime_type.split(';', 1)[0].trim().toLowerCase() : '';
    if (!mime || !Number.isSafeInteger(item.size_bytes) || item.size_bytes < 0) {
      result.unknown_count += 1;
      result.complete = false;
    } else if (item.size_bytes > MAX_ITEM_BYTES) {
      result.too_large_count += 1;
    } else if (SUPPORTED_MIME_TYPES.has(mime)) {
      result.supported_count += 1;
    } else {
      result.unsupported_count += 1;
    }
  }
  return result;
}

export const CLOUD_SELECTION_MAX_ITEM_BYTES = MAX_ITEM_BYTES;
