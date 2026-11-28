// Application-owned graph data admission; this is not a browser heap cap.
export const GRAPH_DATA_BUDGET_VERSION = 'graph-data-budget-v1';
export const GRAPH_DATA_BUDGET = Object.freeze({
  wholeAtlasBytes: 8 * 1024 * 1024,
  wholeAtlasResponseBytes: 2 * 1024 * 1024,
  wholeAtlasMemories: 10_000,
  wholeAtlasNodes: 20_000,
  wholeAtlasEdges: 60_000,
  wholeAtlasLabelChars: 160,
  wholeAtlasCategoryChars: 160,
  wholeAtlasProvenanceChars: 64,
  wholeAtlasEntityLabelChars: 512,
  wholeAtlasSnapshotChars: 128,
  wholeAtlasScopeChars: 256,
  wholeAtlasSampledAtChars: 64,
  queryGraphBytes: 256 * 1024,
  queryTableNodes: 200,
  queryTableEdges: 400,
  querySvgNodes: 120,
  querySvgEdges: 240,
  queryLayoutMs: 32,
  queryFrameIntervalMs: 50,
  queryConsecutiveSlowFrames: 3,
  queryVectorHexChars: 2048,
  bscVectors: 512,
  bscVectorHexChars: 2048,
  receiptEvents: 64,
  receiptBytes: 32 * 1024,
  pointsPerFrame: 1500,
  edgesPerFrame: 4000,
  edgeCandidatesPerFrame: 8000,
  canvasPixelsPerSurface: 1024 * 1024,
  receiptEventsPerReplay: 16,
  atlasTraceEdges: 96,
});

const encoder = new TextEncoder();
export function utf8JsonBytes(value) {
  return encoder.encode(JSON.stringify(value)).byteLength;
}
