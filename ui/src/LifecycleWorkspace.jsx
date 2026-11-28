import React from 'react';

import {COUNT_GROUPS,countFor,labelFor,countGroup,activeFacetGroups,maintenanceActiveFacets,lifecycleTimestamp,reconcileLifecycleCounts} from './lifecycle-overview.mjs';
import './lifecycle-overview.css';
const formatCount=value=>value===null?'Not reported':value.toLocaleString();
function CountRows({values,labels={}}){const group=countGroup(values,labels);return <><p className="lifecycle-count-coverage">{group.state==='complete'?'All displayed categories reported.':group.state==='partial'?'Partial count group: some categories were not reported.':'Count group unavailable: no valid counts reported.'} Missing values do not imply zero or a database inconsistency.</p><dl className="lifecycle-count-rows">{group.rows.map(row=><div className="lifecycle-count-row" key={row.key}><dt>{row.label}</dt><dd aria-label={row.label+': '+formatCount(row.count)}>{formatCount(row.count)}</dd></div>)}</dl></>}

function SummaryCard({ label, value, note }) {
  return <article className="lifecycle-summary-card"><span>{label}</span><strong>{formatCount(value)}</strong><small>{note}</small></article>;
}

export default function LifecycleWorkspace({ overview, onOpen, onOpenLibrary, refreshing=false }) {
  const lifecycle = overview.lifecycle || {};
  const provenance = lifecycle.provenance || {};
  const freshness = lifecycle.stale || {};
  const conflicts = lifecycle.conflicts || {};
  const eventCounts = lifecycle.evidence || {};
  const sourceReviewCount = countFor(lifecycle.maintenance, 'stale_suppressed');
  const unresolvedCount = countFor(lifecycle.maintenance, 'unresolved_conflicts') ?? countFor(conflicts, 'unresolved');
  const actions = Array.isArray(overview.maintenance?.actions) ? overview.maintenance.actions : [];
  const actionLabels = {provenance:'provenance findings',conflict:'unresolved conflict findings',stale:'freshness policy findings'};
  const unknownActiveDates = countFor(overview.inventory?.by_creation_month, 'unknown');
  const time=lifecycleTimestamp(overview.inventory?.sampled_at,refreshing);
  const activeGroups=activeFacetGroups(overview.inventory);
  const reconciliation=reconcileLifecycleCounts(lifecycle.counts,overview.inventory);


  return <section className="lifecycle-workspace" aria-label="Lifecycle overview">
    <section className="lifecycle-snapshot" aria-label="Lifecycle snapshot time"><p>{time.label}: {time.available?<time dateTime={time.iso}>{time.absolute}</time>:'Not reported or invalid'}</p><p role="status">{time.refreshing?'Refresh pending; counts and time show the last successful snapshot.':'Counts describe the last successful overview snapshot.'}</p></section>
    <div className="lifecycle-summary-grid">
      <SummaryCard label="Scoped records" value={countFor(lifecycle.counts, 'all')} note="Includes historical states" />
      <SummaryCard label="Freshness findings" value={sourceReviewCount} note="Returned noncurrent policy labels" />
      <SummaryCard label="Unresolved conflicts" value={unresolvedCount} note="No winner inferred" />
    </div>

    <section className="lifecycle-reconciliation" aria-labelledby="lifecycle-reconciliation-title">
      <h2 id="lifecycle-reconciliation-title">Count reconciliation</h2>
      <p>These totals come from separate reads. A difference is arithmetic only and does not explain why the values differ.</p>
      <div className="lifecycle-reconciliation-sources">
        <article className="lifecycle-reconciliation-source">
          <span className="lifecycle-reconciliation-label">Lifecycle snapshot</span>
          <strong>{formatCount(reconciliation.snapshotTotal)}</strong>
          <p>Scoped records · includes historical lifecycle states</p>
          <small>Sample time: Not reported by lifecycle summary</small>
        </article>
        <article className="lifecycle-reconciliation-source">
          <span className="lifecycle-reconciliation-label">Current library response</span>
          <strong>{formatCount(reconciliation.currentTotal)}</strong>
          <p>Active inventory · current authorized scope</p>
          {time.available?<small>{refreshing?'Last successful response · refresh pending':'Sampled'} <time dateTime={time.iso}>{time.absolute}</time> · {time.age}</small>:<small>Sample time not reported or invalid</small>}
        </article>
      </div>
      {reconciliation.difference===null ? <section className="lifecycle-reconciliation-unavailable" aria-label="Difference unavailable">
        <h3>Difference unavailable</h3>
        {reconciliation.currentTotal===null&&<span>CURRENT TOTAL NOT REPORTED</span>}
        {reconciliation.snapshotTotal===null&&<span>LIFECYCLE SNAPSHOT TOTAL NOT REPORTED</span>}
        <p>{reconciliation.currentTotal===null&&reconciliation.snapshotTotal===null?'Both reported totals are missing or invalid.':reconciliation.currentTotal===null?'Current total is missing or invalid.':'Lifecycle snapshot total is missing or invalid.'} No subtraction is shown; a missing value is not zero.</p>
      </section> : <p className="lifecycle-reconciliation-difference" role="status">Current total − snapshot total = {reconciliation.difference<0?'−':''}{Math.abs(reconciliation.difference).toLocaleString()} · numeric difference only</p>}
    </section>

    <div className="lifecycle-distribution-grid">
      <section className="lifecycle-card" aria-labelledby="lifecycle-provenance-title">
        <h2 id="lifecycle-provenance-title">Source and provenance</h2>
        <p>Stored labels are not independent truth verification.</p>
        <CountRows values={provenance} labels={COUNT_GROUPS.provenance} />
      </section>

      <section className="lifecycle-card" aria-labelledby="lifecycle-freshness-title">
        <h2 id="lifecycle-freshness-title">Freshness and conflict</h2>
        <p>Unknown ages remain unknown; conflict labels do not select a winner.</p>
        <CountRows values={freshness} labels={COUNT_GROUPS.stale} /><h3>Conflict classifications</h3><CountRows values={conflicts} labels={COUNT_GROUPS.conflicts} />
        <dl className="lifecycle-count-rows">
        <div className="lifecycle-count-row lifecycle-derived-row"><dt>Active records with unknown creation date</dt><dd>{formatCount(unknownActiveDates)}</dd></div>
        <div className="lifecycle-count-row lifecycle-derived-row"><dt>Unresolved conflict labels</dt><dd>{formatCount(unresolvedCount)}</dd></div>
        </dl>
        <details className="lifecycle-event-details">
          <summary>Lifecycle evidence event counts</summary>
          <p>These are returned event totals, not memory counts or a timeline of every state change.</p>
          <CountRows values={eventCounts} labels={COUNT_GROUPS.evidence} />
        </details>
      </section>
    </div>

    <section className="lifecycle-card lifecycle-active-facets" aria-label="Exact active-library drill-downs"><h2>Active library drill-downs</h2><p>These counts use the same active-only snapshot and facet definition as the library filters. They are separate from the historical lifecycle and maintenance totals above. A result can span multiple pages.</p>{activeGroups.some(group=>group.supported)?activeGroups.map(group=><details key={group.key}><summary>{group.label} · {group.supported?'exact active filter available':'exact filter not reported'}</summary>{group.rows.length?<dl>{group.rows.map(row=><div className="lifecycle-active-facet" key={row.key}><dt>{labelFor(row.key)}</dt><dd>{formatCount(row.count)} active records</dd>{row.drillable&&onOpenLibrary&&<button type="button" onClick={()=>onOpenLibrary({source:'lifecycle',facet:{key:group.key,state:row.key},reportedCount:row.count,nonce:Date.now()})}>Browse {row.key} records in active library</button>}</div>)}</dl>:<p>Not reported.</p>}</details>):<p>The service did not report a complete supported active-filter contract. Exact drill-downs are unavailable.</p>}<button type="button" onClick={()=>onOpenLibrary?onOpenLibrary({source:'lifecycle',general:true}):onOpen('All memories')}>Open general active library</button></section>

    <section className="lifecycle-maintenance" aria-labelledby="lifecycle-maintenance-title">
      <h2 id="lifecycle-maintenance-title">Maintenance queue</h2>
      <p>Inspect the reported states before taking action in the operator workflow.</p>
      {actions.length ? actions.map((action,index) => {
        const activeMatches=maintenanceActiveFacets(action.kind,activeGroups);
        return <article className="lifecycle-maintenance-row" key={`${action.kind}-${index}`}>
          <h3>{formatCount(countFor(action,'count'))} {actionLabels[action.kind] || labelFor(action.kind)}</h3>
          <p>This maintenance aggregate may include historical records; its count is not an active-inventory row count.</p>
          {activeMatches.length ? <section className="lifecycle-maintenance-matches" aria-label={`Exact active facets matching ${actionLabels[action.kind] || labelFor(action.kind)}`}>
            <h4>Exact active facet reported</h4>
            {activeMatches.map(facet=><div className="lifecycle-maintenance-match" key={`${facet.key}-${facet.state}`}>
              <p><code>{facet.key} = {facet.state}</code><span>{formatCount(facet.count)} active records</span></p>
              <button type="button" onClick={() => onOpenLibrary?onOpenLibrary({source:'lifecycle',facet:{key:facet.key,state:facet.state},reportedCount:facet.count,nonce:Date.now()}):onOpen('All memories')}>Browse {facet.state} records in active library</button>
            </div>)}
          </section> : <p className="lifecycle-maintenance-unavailable">Exact active filter not reported for this finding.</p>}
          <div className="lifecycle-maintenance-general"><small>Destination label: general active library · historical finding is not applied</small>
            <button type="button" onClick={() => onOpenLibrary?onOpenLibrary({source:'lifecycle',general:true}):onOpen('All memories')}>Browse general active inventory</button>
          </div>
        </article>;
      }) : <p>No maintenance findings were reported.</p>}
      <small>This view is read-only. It does not repair, forget, approve, or promote records.</small>
    </section>
  </section>;
}
