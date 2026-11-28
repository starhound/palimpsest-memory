export const ATLAS_FRAME_DIAGNOSTIC_DURATION_MS = 5000;
export const ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS = 2000;

export function percentileFrameInterval(intervals, percentile) {
  const values = (Array.isArray(intervals) ? intervals : []).filter(value => Number.isFinite(value) && value >= 0).sort((a,b)=>a-b);
  if (!values.length || !Number.isFinite(percentile) || percentile <= 0 || percentile > 1) return null;
  return values[Math.max(0,Math.ceil(percentile*values.length)-1)];
}

export function summarizeFrameSample(intervals, counts = {}, durationMs = 0, reason = 'duration') {
  const values = (Array.isArray(intervals) ? intervals : []).filter(value => Number.isFinite(value) && value >= 0);
  return Object.freeze({
    sampleCount: values.length,
    p50Ms: percentileFrameInterval(values,.5),
    p95Ms: percentileFrameInterval(values,.95),
    points: Number.isSafeInteger(counts.points) && counts.points >= 0 ? counts.points : 0,
    edges: Number.isSafeInteger(counts.edges) && counts.edges >= 0 ? counts.edges : 0,
    durationMs: Math.max(0,Math.min(ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,Number.isFinite(durationMs)?durationMs:0)),
    reason,
  });
}

/** Start a bounded local RAF sample. Dependencies are injectable for deterministic tests. */
export function startAtlasFrameSample({
  requestFrame = callback => requestAnimationFrame(callback),
  cancelFrame = id => cancelAnimationFrame(id),
  scheduleTimeout = (callback,delay) => setTimeout(callback,delay),
  clearScheduledTimeout = id => clearTimeout(id),
  now = () => performance.now(),
  getCounts = () => ({}),
  onComplete = () => {},
  durationMs = ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,
  maxIntervals = ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS,
} = {}) {
  const boundedDuration = Math.max(1,Math.min(ATLAS_FRAME_DIAGNOSTIC_DURATION_MS,Number.isFinite(durationMs)?durationMs:ATLAS_FRAME_DIAGNOSTIC_DURATION_MS));
  const boundedIntervals = Number.isSafeInteger(maxIntervals) ? Math.max(1,Math.min(ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS,maxIntervals)) : ATLAS_FRAME_DIAGNOSTIC_MAX_INTERVALS;
  const startedAt = now();
  const intervals = [];
  let previousTimestamp = null;
  let active = true;
  let frameId = null;
  let timeoutId = null;

  const finish = (reason, notify = true) => {
    if (!active) return null;
    active = false;
    if (frameId !== null) cancelFrame(frameId);
    if (timeoutId !== null) clearScheduledTimeout(timeoutId);
    let counts = {};
    try { counts = getCounts() || {}; } catch {}
    const result = summarizeFrameSample(intervals,counts,now()-startedAt,reason);
    if (notify) onComplete(result);
    return result;
  };
  const onFrame = timestamp => {
    if (!active) return;
    const currentTimestamp = Number.isFinite(timestamp) ? timestamp : now();
    if (previousTimestamp !== null) intervals.push(Math.max(0,currentTimestamp-previousTimestamp));
    previousTimestamp = currentTimestamp;
    if (intervals.length >= boundedIntervals) { finish('sample_limit'); return; }
    if (now()-startedAt >= boundedDuration) { finish('duration'); return; }
    frameId = requestFrame(onFrame);
  };
  timeoutId = scheduleTimeout(()=>finish('duration'),boundedDuration);
  frameId = requestFrame(onFrame);
  return Object.freeze({
    stop: () => finish('stopped'),
    cancel: () => finish('cancelled',false),
    get active() { return active; },
  });
}
