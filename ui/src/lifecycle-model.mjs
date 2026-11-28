// Stored policy/lifecycle labels, never a truth score or eligibility decision.
const FACETS = [
 ['status', 'Record state', {
  active:['●','Active record','Stored as active; this alone does not make a record recall-eligible.'],
  superseded:['↪','Superseded record','A later revision replaced this record; history is preserved.'],
  deleted:['×','Deleted record','Forgotten content must not be used for recall.'],
  tombstoned:['×','Tombstoned record','Retained deletion marker, not available recall evidence.'],
  expired:['◷','Expired record','Its validity period has ended.'],
 }],
 ['provenance_status', 'Provenance', {
  verified:['◇','Evidence bound','Source binding was recorded; this is not independent truth verification.'],
  legacy:['△','Unverified provenance','Legacy record without the current verified evidence binding.'],
  imported:['△','Imported provenance','Imported evidence label, not independent source verification.'],
  unverifiable:['?','Unverifiable provenance','Current evidence is insufficient to verify the source binding.'],
  superseded:['↪','Superseded provenance','The recorded source evidence has been replaced.'],
 }],
 ['stale_status', 'Freshness', {
  current:['○','Current policy label','Freshness policy labels it current; not proof of current truth.'],
  revalidated:['↻','Evidence revalidated','An explicit evidence match was recorded, not a truth probability.'],
  unverifiable:['◷','Freshness unverified','Insufficient matching evidence; do not infer freshness from recency.'],
  superseded:['↪','Changed evidence','Source evidence changed; review is needed before recall.'],
 }],
 ['conflict_status', 'Conflict', {
  none:['–','No recorded conflict','No conflict label is recorded; absence is not proof of agreement.'],
  unresolved:['!','Unresolved conflict','Competing claims require explicit review; do not pick the newest claim.'],
  resolved_winner:['◆','Selected claim','Authority or explicit confirmation selected this claim; alternatives remain.'],
  resolved_alternative:['◇','Alternative claim','Retained alternative to the explicitly selected claim.'],
  forgotten:['×','Forgotten conflict','Conflict history is retained without making forgotten content eligible.'],
 }],
];
export function lifecycleLabels(record) {
 return FACETS.map(([key,facet,values])=>{
  const raw=record?.[key];
  const state=key==='conflict_status' && Object.hasOwn(record||{},key) && raw===null?'none':raw;
  const known=typeof state==='string' && Object.hasOwn(values,state);
  const [glyph,label,description]=known?values[state]:['?',facet+' unknown','Missing or unsupported label; no favorable state or truth score is inferred.'];
  return {key,state:known?state:'unknown',glyph,label,description};
 });
}

export const LIFECYCLE_LEGEND = FACETS.flatMap(([key,,values])=>Object.entries(values).map(([state,[glyph,label,description]])=>({key,state,glyph,label,description})));
export function graphLifecycle(node) {
 return node?.lifecycle?.version==='memory-lifecycle-labels-v1'?node.lifecycle:{};
}
