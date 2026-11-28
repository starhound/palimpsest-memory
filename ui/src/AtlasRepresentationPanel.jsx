import React, { useEffect, useMemo, useState } from 'react';
import './atlas-representation.css';
import {bscDistanceDistribution,bscProjectionMetadata,clampBscDifferencePage,sortBscNeighbors} from './atlas-bsc-space.mjs';
import {paginateStatusRows} from './atlas-exploration-controls.mjs';
import AtlasFrameTimeDiagnostic from './AtlasFrameTimeDiagnostic.jsx';

const number = value => typeof value === 'number' && Number.isFinite(value) ? value.toFixed(4) : 'Not reported';
const RECALL_SCORE_FIELDS = [['lex_score','Lexical'],['holo_score','BSC component'],['entity_score','Entity'],['rehearsal_score','Rehearsal'],['score','Final score'],['bsc_similarity','Raw BSC similarity']];
const UNAVAILABLE_LABELS = Object.freeze({ source_limit: 'source limit', empty: 'empty code', batch_limit: 'batch limit', unavailable: 'unavailable' });

export default function AtlasRepresentationPanel({
  view, state, graph, neighbors, nearestLimit = 8, nearestSort = 'most', onNearestLimit, onNearestSort,
  selected, selectedPlacement, memoryNodes = [], statusByMemoryId = new Map(), unavailableRows = new Map(),
  comparisonMemoryId = '', onComparisonMemoryId, pairComparison, pinnedPair = null, pinnedPairComparison = null, pinnedPairStatus = '', onPinPair, onClearPinnedPair, canPinPair = false,
  recall, recallQuery, recallHistory = [], activeRecallId, compareRecallId, recallHistoryDiff,
  onRecallSnapshotChange, onCompareRecallHistoryChange, compareRecallIds = [], onToggleRecallComparison, comparisonRows = [],
  showRecallResults, recallForm, onSelect, onSelectPreservingView = onSelect, frameCounts,
}) {
  const [unavailableStatus, setUnavailableStatus] = useState('all');
  const [unavailablePage, setUnavailablePage] = useState(0);
  const [comparisonOpen, setComparisonOpen] = useState(false);
  const [comparisonSearch, setComparisonSearch] = useState('');
  const [differencePage, setDifferencePage] = useState(0);
  const [distancePreview, setDistancePreview] = useState(null);
  const [distancePreviewLimit, setDistancePreviewLimit] = useState(20);
  const nodeById = useMemo(() => new Map(graph.nodes.map(node => [node.id, node])), [graph.nodes]);
  const currentMemory = selected?.type === 'memory' ? selected : null;
  const orderedNeighbors = useMemo(() => sortBscNeighbors(neighbors,nearestSort,nodeById), [neighbors, nearestSort, nodeById]);
  const visibleNeighbors = orderedNeighbors.slice(0, nearestLimit);
  const distanceDistribution = useMemo(() => bscDistanceDistribution(state.space,currentMemory?.id), [state.space,currentMemory?.id]);
  const activeDistanceBin = distancePreview && distancePreview.nodeId === currentMemory?.id ? distanceDistribution.bins[distancePreview.index] : null;
  const statusOptions = [...unavailableRows.keys()].filter(status => Object.hasOwn(UNAVAILABLE_LABELS, status)).sort();
  const filteredUnavailable = unavailableStatus === 'all'
    ? statusOptions.flatMap(status => unavailableRows.get(status) || [])
    : unavailableRows.get(unavailableStatus) || [];
  const pageSize = 20;
  const unavailablePageView = paginateStatusRows(filteredUnavailable,unavailablePage,pageSize);
  const pageCount = unavailablePageView.pageCount;
  const currentUnavailable = unavailablePageView.rows;
  const comparisonMatches = useMemo(() => {
    const query = comparisonSearch.trim().toLocaleLowerCase();
    if (!query) return { rows: [], total: 0 };
    const rows = memoryNodes.filter(memory => `${memory.label || ''} ${memory.memory_id || ''}`.toLocaleLowerCase().includes(query)).sort((a,b) => String(a.label || '').localeCompare(String(b.label || '')) || String(a.memory_id).localeCompare(String(b.memory_id)));
    return { rows: rows.slice(0,20), total: rows.length };
  }, [comparisonSearch, memoryNodes]);
  const scoreValue = (row, key) => row[key] == null || row[key] === '' ? 'Not reported' : String(row[key]);
  const activeSnapshot = recallHistory.find(snapshot => snapshot.id === activeRecallId);
  const projection = bscProjectionMetadata(state.space);
  const projectionValue = value => value == null ? (state.status === 'loading' ? 'Loading' : 'Not reported') : value.toLocaleString();
  const projectionMethodLabel = projection.method === 'fastmap-3d-normalized-hamming-v1' ? 'FastMap v1 · normalized Hamming' : projection.method;
  const uncheckedMemoryCount = state.status === 'ready' && Number.isSafeInteger(memoryNodes.length) && Number.isSafeInteger(state.loaded)
    ? Math.max(0, memoryNodes.length - state.loaded)
    : null;
  useEffect(() => setDifferencePage(0), [currentMemory?.id, comparisonMemoryId]);
  const differencePageSize = 16;
  const differencePositions = pairComparison?.status === 'compared' ? pairComparison.positions || [] : [];
  const currentDifferencePage = clampBscDifferencePage(differencePage, pairComparison?.differingBits, differencePageSize);
  const visibleDifferencePositions = differencePositions.slice(currentDifferencePage * differencePageSize, (currentDifferencePage + 1) * differencePageSize);
  const differenceBytes = [...new Set(visibleDifferencePositions.map(position => Math.floor(position / 8)))];

  return <section className="atlas-representation-panel" aria-label="Engine representation" data-bsc-status={state.status}>
    <p className="eyebrow">ONE SPHERE · LAYERED EVIDENCE</p>
    <h3>{view === 'bsc' ? 'Inside memory space' : 'Recall on this sphere'}</h3>
    {recallForm}
    {!showRecallResults && <p>Recall result overlay hidden. Run a query or enable Recall results to show it.</p>}
    {view === 'bsc' && <>
      <p className="atlas-bsc-coverage" role="status">{state.status === 'ready' ? `${state.space.encodedCount} encoded projections loaded · up to ${memoryNodes.length.toLocaleString()} memories in the collection` : state.status === 'loading' ? `Loading engine representations · ${state.loaded} records checked` : state.error || 'Waiting for the current collection'}</p>
      {state.status === 'error' && <button type="button" onClick={state.retry}>Retry representations</button>}
      <p>Positions approximate the engine’s binary-code distances in 3D. Exact similarity appears below; proximity is not proof that facts agree.</p>
      <section className="atlas-projection-disclosure" aria-label="Projection membership disclosure" data-projection-status={state.status} data-projection-method={projection.method || 'not-reported'}>
        <p className="atlas-projection-eyebrow">{projection.method === 'fastmap-3d-normalized-hamming-v1' ? 'FASTMAP V1 · CURRENT ENCODED SET' : 'BOUNDED PROJECTION'}</p>
        <h4>Projection membership</h4>
        <dl>
          <div><dt>Method</dt><dd>{projectionMethodLabel || (state.status === 'loading' ? 'Not available until this snapshot finishes loading' : 'Not reported')}</dd></div>
          <div><dt>Encoded vectors projected</dt><dd>{projectionValue(projection.encodedCount)}</dd></div>
          <div><dt>Encoded vectors omitted by projection cap</dt><dd>{projectionValue(projection.omittedVectorCount)}</dd></div>
          {uncheckedMemoryCount > 0 && <div><dt>Memory records outside the bounded representation request</dt><dd>{uncheckedMemoryCount.toLocaleString()} · encoding not checked</dd></div>}
        </dl>
        {projection.method === 'fastmap-3d-normalized-hamming-v1' ? <p>FastMap selects deterministic pivots from the current encoded set, then centers and scales it to radius 230. Membership changes can shift projected coordinates; they are not stable across revisions.</p> : projection.method ? <p>Method identifier {projection.method}; its projection basis details are not reported. No coordinate stability is inferred.</p> : <p>Projection basis metadata is not reported for this snapshot. No basis or coordinate stability is inferred.</p>}
        <p className="atlas-projection-separation">Stored positions are organizational. Exact comparisons use all 8,192 bits; proximity is not proof of agreement.</p>
      </section>

      <AtlasFrameTimeDiagnostic counts={frameCounts}/>

      {selected && <div className="atlas-placement" data-placement={selectedPlacement?.kind || 'unknown'}>
        <strong>{selectedPlacement?.label || 'BSC status not reported'}</strong>
        {selectedPlacement?.status && <span>Engine status: <code>{selectedPlacement.status}</code></span>}
        <small>Position is not a truth or retrieval score.</small>
      </div>}
      {!!unavailableRows.size && <section className="atlas-unavailable-codes" aria-label="Unavailable BSC codes">
        <h4>Codes without a displayed projection</h4>
        <p>Only engine statuses returned for this snapshot are grouped here. “Empty” is a returned code status; records outside the vector request budget are not classified.</p>
        <label>Returned representation status<select aria-label="Filter memories by returned BSC status" value={unavailableStatus} onChange={event => { setUnavailableStatus(event.target.value); setUnavailablePage(0); }}>
          <option value="all">All returned unavailable statuses</option>{statusOptions.map(status => <option key={status} value={status}>{UNAVAILABLE_LABELS[status]} · {unavailableRows.get(status).length}</option>)}
        </select></label>
        <ul>{currentUnavailable.map(node => <li key={node.id}><button type="button" onClick={() => onSelectPreservingView(node.id)}>{node.label || 'Stored memory'} · {UNAVAILABLE_LABELS[statusByMemoryId.get(node.memory_id)]}</button></li>)}</ul>
        <p role="status">Showing {filteredUnavailable.length ? unavailablePage * pageSize + 1 : 0}–{Math.min(filteredUnavailable.length, (unavailablePage + 1) * pageSize)} of {filteredUnavailable.length} returned unavailable records. Missing display status does not imply retrieval ineligibility.</p>
        {pageCount > 1 && <div className="atlas-unavailable-pagination"><button type="button" disabled={unavailablePage <= 0} onClick={() => setUnavailablePage(page => Math.max(0, page - 1))}>Previous status page</button><span>Page {unavailablePage + 1} of {pageCount}</span><button type="button" disabled={unavailablePage + 1 >= pageCount} onClick={() => setUnavailablePage(page => Math.min(pageCount - 1, page + 1))}>Next status page</button></div>}
      </section>}
      <h4>Nearest by BSC</h4>
      {!currentMemory ? <><p>Select a memory to compare its code with this projected collection.</p><section className="atlas-bsc-distance-distribution" aria-label="Exact BSC distance distribution"><h4>Exact BSC distance distribution</h4><p>Select a memory with a retained encoded vector to compute exact distance bins.</p><p>No distance bins are shown without a selected comparison vector.</p></section></> : !state.space?.representations.has(currentMemory.id) ? <><p>This point has no available BSC code in the retained comparison set; organizational positions are not used as a substitute.</p><section className="atlas-bsc-distance-distribution" aria-label="Exact BSC distance distribution"><h4>Exact BSC distance distribution</h4><div className="atlas-bsc-distance-unavailable" role="status"><p>The selected memory vector is not present in the retained comparison set, so no distance bins are shown.</p><p>Returned status: <code>{statusByMemoryId.get(currentMemory.memory_id) || 'not reported'}</code> · retained encoded vectors: {state.space?.encodedCount ?? 'not available'} · client cap: {distanceDistribution.cap}.</p><p>Encoded rows outside the retained set are excluded; this is not a corpus-wide distribution.</p></div></section></> : <>
        <p>Exact Hamming comparison · higher is more similar · −1 to 1. Violet lines continue to show the nearest eight; this list is only a local ordering of the loaded codes.</p>
        <div className="atlas-bsc-list-controls"><label>Show nearest codes<select aria-label="BSC comparison list size" value={nearestLimit} onChange={event => onNearestLimit(Number(event.target.value))}><option value={8}>8</option><option value={16}>16</option><option value={32}>32</option></select></label><label>Sort candidates<select aria-label="Sort BSC candidates" value={nearestSort} onChange={event => onNearestSort(event.target.value)}><option value="most">Most similar</option><option value="least">Least similar</option><option value="label">Label</option></select></label></div>
        <p role="status">Showing {visibleNeighbors.length} of {orderedNeighbors.length} encoded candidates. This is an exact comparison list, not a relevance threshold.</p>
        <ul className="atlas-bsc-neighbors">{visibleNeighbors.map(row => <li key={row.nodeId}><button data-bsc-neighbor={row.nodeId} data-differing-bits={row.differingBits} onClick={() => onSelect(row.nodeId)}><span>{nodeById.get(row.nodeId)?.label || row.nodeId}</span><b data-bsc-similarity={row.similarity}>{number(row.similarity)}</b><small>{row.differingBits} differing bits / 8,192</small></button></li>)}</ul>
        {!orderedNeighbors.length && <p>No other encoded memories are available to compare.</p>}
        <section className="atlas-bsc-distance-distribution" aria-label="Exact BSC distance distribution">
          <h4>Exact BSC distance distribution</h4>
          {distanceDistribution.status !== 'available' ? <div className="atlas-bsc-distance-unavailable" role="status">
            <p>The selected memory vector is not present in the retained comparison set, so no distance bins are shown.</p>
            <p>Returned status: <code>{statusByMemoryId.get(currentMemory.memory_id) || 'not reported'}</code> · retained encoded vectors: {state.space?.encodedCount ?? 'not available'} · client cap: {distanceDistribution.cap}.</p>
            <p>Encoded rows outside the retained set are excluded; this is not a corpus-wide distribution.</p>
          </div> : <>
            <p className="atlas-bsc-distance-scope">Exact Hamming distance · 8,192 bits per vector · normalized distance is differing bits ÷ 8,192. Bins are lower-inclusive and upper-exclusive; the final bin includes 1.00.</p>
            <p className="atlas-bsc-distance-count" role="status">Compared {distanceDistribution.comparedCount} loaded encoded peers; selected memory excluded · {distanceDistribution.retainedVectorCount} retained vectors · client cap {distanceDistribution.cap}.</p>
            <div className="atlas-bsc-distance-bars" aria-hidden="true">{distanceDistribution.bins.map(bin=>{const max=Math.max(1,...distanceDistribution.bins.map(item=>item.members.length));return <div className="atlas-bsc-distance-bar-row" key={bin.index}><span>{bin.label}</span><span className="atlas-bsc-distance-track"><i style={{width:`${bin.members.length/max*100}%`}}/></span><b>{bin.members.length}</b></div>})}</div>
            <div className="atlas-bsc-distance-table-scroll" tabIndex="0" role="region" aria-label="Exact BSC distance bin table">
              <table><caption>Loaded peer counts by normalized exact distance</caption><thead><tr><th scope="col">Distance range</th><th scope="col">Peers</th><th scope="col">Preview</th></tr></thead><tbody>{distanceDistribution.bins.map(bin=><tr key={bin.index}><th scope="row">{bin.label}</th><td>{bin.members.length}</td><td><button type="button" data-bsc-distance-bin={bin.index} aria-pressed={activeDistanceBin?.index===bin.index} onClick={()=>{setDistancePreview({nodeId:currentMemory.id,index:bin.index});setDistancePreviewLimit(20)}}>Preview {bin.label}</button></td></tr>)}</tbody></table>
            </div>
            {state.space.projectionOmittedCount>0&&<p className="atlas-bsc-distance-note">{state.space.projectionOmittedCount} encoded rows in the received representation response were outside the retained client cap and are not counted.</p>}
            <p className="atlas-bsc-distance-note">Distance distribution only · not confidence or factual agreement. No corpus-wide distribution is inferred.</p>
            {activeDistanceBin&&<section className="atlas-bsc-distance-preview" aria-label={`Loaded peers in distance bin ${activeDistanceBin.label}`}>
              <h5>{activeDistanceBin.label} · {activeDistanceBin.members.length} loaded peers</h5>
              {!activeDistanceBin.members.length?<p>No retained encoded peers fall in this bin.</p>:<>
                <p>Exact members from the retained set. Selecting this preview does not submit a retrieval or change stored data.</p>
                <ol>{activeDistanceBin.members.slice(0,distancePreviewLimit).map(member=>{const node=nodeById.get(member.nodeId);return <li key={member.nodeId}><strong>{node?.label||member.memoryId}</strong><code>{member.memoryId}</code><small>{member.differingBits} differing bits / 8,192 · normalized {member.distance.toFixed(4)}</small></li>})}</ol>
                {activeDistanceBin.members.length>distancePreviewLimit&&<button type="button" onClick={()=>setDistancePreviewLimit(limit=>Math.min(activeDistanceBin.members.length,limit+20))}>Show more peers · {activeDistanceBin.members.length-distancePreviewLimit} remaining</button>}
              </>}
            </section>}
          </>}
        </section>
        <label>Find a memory in this loaded collection<input aria-label="Find any loaded memory for exact BSC comparison" maxLength={320} value={comparisonSearch} onChange={event => setComparisonSearch(event.target.value)} placeholder="Search loaded labels or exact IDs; no request is sent"/></label>
        {!!comparisonSearch.trim()&&<p role="status">{comparisonMatches.total.toLocaleString()} local matches · showing {comparisonMatches.rows.length} of at most 20 per search. No representation request is made by this selector.</p>}
        <label>Compare with selected loaded memory<select aria-label="Compare selected memory with another encoded memory" value={comparisonMemoryId} onChange={event => onComparisonMemoryId(event.target.value)}><option value="">Choose one of the local matches</option>{comparisonMemoryId&&!comparisonMatches.rows.some(memory=>memory.id===comparisonMemoryId)&&memoryNodes.find(memory=>memory.id===comparisonMemoryId)&&<option value={comparisonMemoryId}>{memoryNodes.find(memory=>memory.id===comparisonMemoryId).label||comparisonMemoryId} · selected</option>}{comparisonMatches.rows.map(memory => {
          const status = state.space.representations.has(memory.id) ? 'encoded' : statusByMemoryId.get(memory.memory_id);
          const suffix = status === 'encoded' ? 'encoded' : status ? `engine status: ${status}` : 'BSC status not reported';
          return <option key={memory.id} value={memory.id}>{memory.label || memory.memory_id} · {suffix}</option>;
        })}</select></label>
        {comparisonMemoryId && <section className="atlas-bsc-pair" aria-label="Exact BSC pair comparison" data-pair-status={pairComparison?.status || 'unavailable'}>
          {comparisonMemoryId === currentMemory.id ? <p role="status">Select a different memory to compare codes.</p> : pairComparison?.status === 'compared' ? <>
            <p role="status">Exact pairwise BSC distance: <strong>{pairComparison.differingBits} of 8,192 differing bits</strong> · similarity {number(pairComparison.similarity)}. These are raw vector differences only; positions have no assigned natural-language meaning.</p>
            {pairComparison.differingBits === 0 ? <p role="status">The returned vectors are identical. No differing bit positions.</p> : <>
              <h5>Differing bit positions</h5>
              <p className="atlas-bsc-difference-summary" aria-live="polite">Showing positions {currentDifferencePage * differencePageSize + 1}–{currentDifferencePage * differencePageSize + visibleDifferencePositions.length} of {pairComparison.differingBits}; {Math.max(0, pairComparison.differingBits - visibleDifferencePositions.length)} not shown on this page. Positions are 0-based from the first byte, most-significant bit first.</p>
              <div className="atlas-bsc-difference-groups" aria-label="Differing bit positions grouped by byte">
                {differenceBytes.map(byteIndex => <div className="atlas-bsc-difference-byte" key={byteIndex} data-byte-index={byteIndex}>
                  <strong>Byte {String(byteIndex).padStart(3, '0')}</strong>
                  <code>bits {visibleDifferencePositions.filter(position => Math.floor(position / 8) === byteIndex).map(position => position % 8).join(', ')}</code>
                </div>)}
              </div>
              {pairComparison.differingBits > differencePageSize && <div className="atlas-bsc-difference-pagination" aria-label="Differing bit position pages">
                <button type="button" disabled={currentDifferencePage === 0} onClick={() => setDifferencePage(Math.max(0, currentDifferencePage - 1))}>Previous 16 positions</button>
                <span>Page {currentDifferencePage + 1} of {Math.ceil(pairComparison.differingBits / differencePageSize)}</span>
                <button type="button" disabled={(currentDifferencePage + 1) * differencePageSize >= pairComparison.differingBits} onClick={() => setDifferencePage(Math.min(Math.ceil(pairComparison.differingBits / differencePageSize) - 1, currentDifferencePage + 1))}>Next 16 positions</button>
              </div>}
            </>}
          </> : <p role="status">Comparison unavailable. Returned status for the selected memory: <code>{statusByMemoryId.get(memoryNodes.find(memory => memory.id === comparisonMemoryId)?.memory_id) || 'not reported'}</code>. One or both exact vectors are unavailable; no difference list is shown.</p>}
          <button type="button" className="atlas-pin-pair-button" disabled={!canPinPair||!currentMemory||!comparisonMemoryId||comparisonMemoryId===currentMemory.id} onClick={()=>onPinPair?.({leftId:currentMemory.id,rightId:comparisonMemoryId})}>Pin this exact pair</button>
        </section>}
        {pinnedPair&&<section className="atlas-pinned-pair" aria-label="Pinned exact memory pair" data-pair-status={pinnedPairComparison?.status||'unavailable'} data-left-id={pinnedPair.leftId} data-right-id={pinnedPair.rightId}>
          <p className="atlas-pinned-pair-kicker">PAIR PERSISTS · FOCUS MOVES INDEPENDENTLY</p>
          <h4>Pinned exact memory pair</h4>
          <p className="atlas-pinned-pair-members"><span>{memoryNodes.find(memory=>memory.id===pinnedPair.leftId)?.label||'Memory A'}</span><span>{memoryNodes.find(memory=>memory.id===pinnedPair.rightId)?.label||'Memory B'}</span></p>
          {pinnedPairComparison?.status==='compared'?<p role="status">Exact BSC distance: <strong>{pinnedPairComparison.differingBits.toLocaleString()} of 8,192 bits differ</strong> · similarity {number(pinnedPairComparison.similarity)}. Raw vector comparison only; it does not establish a stored relation or explain why records differ.</p>:<p role="status">Exact comparison is unavailable for one or both pinned vectors. Returned statuses: <code>{statusByMemoryId.get(memoryNodes.find(memory=>memory.id===pinnedPair.leftId)?.memory_id)||'not reported'}</code> and <code>{statusByMemoryId.get(memoryNodes.find(memory=>memory.id===pinnedPair.rightId)?.memory_id)||'not reported'}</code>. No difference value is inferred.</p>}
          <p className="atlas-pinned-pair-boundary">The pair remains fixed while focus selection changes. It clears if either memory leaves the current authorized set or scope.</p>
          <button type="button" onClick={onClearPinnedPair}>Clear pair</button>
        </section>}{!pinnedPair&&pinnedPairStatus&&<p className="atlas-pinned-pair-cleared" role="status">{pinnedPairStatus}</p>}
      </>}
    </>}

    {view === 'stored' && <aside className="atlas-stored-placement-disclosure" aria-label="Stored layout positions">
      <strong>Stored layout · organizational positions</strong>
      <p>These stored placements are separate from the FastMap BSC projection and are not normalized by encoded-vector membership.</p>
    </aside>}

    {recallHistory.length > 0 && <section className="atlas-recall-history" aria-label="Recent recall snapshots">
      <h4>Recent recall snapshots</h4>
      <label>Inspect a returned snapshot<select aria-label="Recall snapshot history" value={activeRecallId || ''} onChange={event => onRecallSnapshotChange(event.target.value)}>
        <option value="">Current recall request</option>{recallHistory.map(snapshot => <option key={snapshot.id} value={snapshot.id}>“{snapshot.query}” · {snapshot.results.length} results</option>)}
      </select></label>
      {activeSnapshot && <><p>Snapshot query: “{activeSnapshot.query}” · {activeSnapshot.results.length} returned IDs · retrieval method {activeSnapshot.retrievalMethod || 'not reported'}. Kept only in this mounted view; history clears when the authorized collection snapshot changes.</p>
        {recallHistory.length > 1 && <label>Compare returned IDs with<select aria-label="Compare recall snapshot history" value={compareRecallId} onChange={event => onCompareRecallHistoryChange(event.target.value)}><option value="">Choose another snapshot</option>{recallHistory.filter(snapshot => snapshot.id !== activeSnapshot.id).map(snapshot => <option key={snapshot.id} value={snapshot.id}>“{snapshot.query}” · {snapshot.results.length} results</option>)}</select></label>}
        {recallHistoryDiff && <div role="status"><p>Query-to-query returned-ID difference: {recallHistoryDiff.sharedCount} shared, {recallHistoryDiff.leftOnlyCount} only in this snapshot, {recallHistoryDiff.rightOnlyCount} only in the comparison. This is not a quality or truth measure.</p><ol>{recallHistoryDiff.rankChanges.map(change => <li key={change.id}><code>{change.id}</code> · rank {change.leftRank} → {change.rightRank}</li>)}</ol></div>}
      </>}
    </section>}

    {showRecallResults && <>
      <h4>Returned recall results</h4>
      {recall.busy ? <p role="status">Running the engine’s hybrid recall…</p> : recall.error ? <p role="alert">{recall.error}</p> : !recall.results ? <p>Run a recall query to highlight actual returned memories and inspect their scores.</p> : <>
        <p role="status">{recall.results.length} results returned in engine order for “{recallQuery || 'query not reported'}”. Gold rings identify returned rank; this is not an internal traversal.</p>
        <p aria-live="polite">{compareRecallIds.length} of {3} recall results selected for comparison.</p>
        <ol className="atlas-recall-results">{recall.results.map((row,index) => <li key={row.id} data-recall-result={row.id}>
          <button onClick={() => onSelect(row.nodeId)} disabled={!row.nodeId}><b data-recall-rank={index+1}>Returned rank {index+1}</b><span>{row.content?.slice(0,160) || 'Returned memory'}</span></button>
          <button type="button" aria-pressed={compareRecallIds.includes(row.id)} disabled={!compareRecallIds.includes(row.id) && compareRecallIds.length >= 3} onClick={() => { onToggleRecallComparison(row.id); setComparisonOpen(true); }}>Compare this returned result</button>
          <dl>{RECALL_SCORE_FIELDS.map(([key,label]) => <div key={key}><dt>{label}</dt><dd data-score-component={key}>{row[key] == null || row[key] === '' ? 'Not reported' : number(row[key])}</dd></div>)}</dl>
          <p>Native scoring: {row.native_hms_status || 'not reported'}</p>
          {!row.nodeId && <p>Outside the loaded sphere. Refresh the collection to place this result.</p>}
        </li>)}</ol>
        {comparisonOpen && comparisonRows.length > 0 && <section className="atlas-recall-comparison" aria-label="Selected returned recall comparison">
          <h4>Compare selected returned results</h4><p>Values below come from this engine response. Missing score components remain not reported; no scores are recalculated.</p>
          <div className="atlas-recall-table-scroll" tabIndex="0" role="region" aria-label="Recall comparison table, scrollable"><table><caption>Returned rank and score components</caption><thead><tr><th scope="col">Returned field</th>{comparisonRows.map(row => <th scope="col" key={row.id}>{row.id}</th>)}</tr></thead><tbody>
            {[["rank","Returned rank"],['score','Final score'],['lex_score','Lexical'],['holo_score','BSC component'],['entity_score','Entity'],['rehearsal_score','Rehearsal'],['category','Category'],['nodeId','Node in loaded sphere']].map(([key,label]) => <tr key={key}><th scope="row">{label}</th>{comparisonRows.map(row => <td key={row.id}>{key === 'nodeId' ? (row.nodeId ? 'Yes' : 'No') : key === 'rank' ? String(row.rank ?? recall.results.indexOf(row) + 1) : scoreValue(row,key)}</td>)}</tr>)}
          </tbody></table></div><button type="button" onClick={() => setComparisonOpen(false)}>Close comparison</button>
        </section>}
      </>}
    </>}
    <p className="atlas-count-note">{view === 'bsc' ? 'Codes are derived from current stored content. This view does not save vectors, create memories, or establish retrieval eligibility.' : 'Recall uses the engine’s returned order and scores; it does not move memory positions.'}</p>
  </section>;
}
