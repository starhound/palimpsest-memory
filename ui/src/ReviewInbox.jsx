import React, { useCallback, useEffect, useRef, useState } from 'react';
import ConfirmDialog from './ConfirmDialog.jsx';
import './review-inbox.css';
import { makeReviewDecisionReceipt } from './review-decision-receipt.mjs';
import { sourceGroupOf } from './review-source-grouping.mjs';

const rowsOf = data => Array.isArray(data?.results) ? data.results
  : Array.isArray(data?.candidates) ? data.candidates
    : Array.isArray(data?.proposals) ? data.proposals
      : Array.isArray(data?.items) ? data.items : [];
const text = (value, fallback = 'Not reported') =>
  value === null || value === undefined || value === '' ? fallback : String(value);
const announcementText = (value, fallback) => {
  const label = text(value, fallback).replace(/\s+/g, ' ').trim();
  return label.length > 160 ? `${label.slice(0, 157)}…` : label;
};
const proposalId = row => row?.proposal_id ?? row?.id ?? '';
const proposalStatement = row => row?.statement ?? row?.content ?? row?.proposal;
const evidenceRows = row => Array.isArray(row?.evidence) ? row.evidence
  : Array.isArray(row?.passages) ? row.passages
    : Array.isArray(row?.citations) ? row.citations : [];
const citationOf = evidence => evidence?.citation ?? evidence ?? {};
const evidenceText = evidence => evidence?.excerpt ?? evidence?.text ?? evidence?.content;
const sourceNameOf = row => {
  const first = evidenceRows(row)[0];
  const citation = citationOf(first);
  return citation.document ?? citation.title ?? citation.path ?? citation.file_path
    ?? row?.source_title ?? row?.source_name;
};
const sourceRevisionOf = row => {
  const first = evidenceRows(row)[0];
  const citation = citationOf(first);
  return citation.revision ?? citation.commit ?? row?.source_revision;
};
const sourceLocationOf = evidence => {
  const citation = citationOf(evidence);
  return citation.location ?? citation.page ?? citation.lines ?? citation.line_range
    ?? (Number.isInteger(citation.chunk) ? `Passage ${citation.chunk + 1}` : undefined);
};

async function statementHash(value) {
  if (typeof value !== 'string' || !value) return null;
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value));
  return [...new Uint8Array(digest)].map(byte => byte.toString(16).padStart(2, '0')).join('');
}

function ReviewState({ label, value }) {
  if (value === undefined || value === null || value === '') return null;
  return <div className="review-state-row"><span>{label}</span><b>{typeof value === 'boolean' ? (value ? 'Confirmed' : 'Not confirmed') : String(value)}</b></div>;
}
function consentSummary(value, fallback) {
  if (!value || !Number.isSafeInteger(value.version) || typeof value.state !== 'string') return fallback;
  return `v${value.version} · ${value.state} · ${value.explicit === true ? 'explicit consent recorded' : 'no explicit grant recorded'}`;
}

function SourcePassages({ row, onOpen }) {
  const passages = evidenceRows(row);
  return <>
    {passages.length ? passages.map((evidence, index) => {
      const citation = citationOf(evidence);
      const passage = evidenceText(evidence);
      const rawUrl = citation.url ?? citation.web_url ?? citation.source_url;
      let url = null;
      try { const parsed = new URL(rawUrl); if (['https:', 'http:'].includes(parsed.protocol)) url = parsed.href; } catch {}
      return <article className="review-passage" key={evidence.chunk_id ?? index}>
        <div className="review-passage-heading">
          <b>{text(citation.document ?? citation.title ?? citation.path ?? citation.file_path, 'Cited source')}</b>
          <span>{[citation.revision ?? citation.commit, sourceLocationOf(evidence)].filter(Boolean).join(' · ') || 'Location unavailable'}</span>
        </div>
        <blockquote>{text(passage, 'The exact cited passage was not returned.')}</blockquote>
        {url && <a className="review-open-source" href={url} target="_blank" rel="noreferrer">Open original document ↗</a>}
      </article>;
    }) : <p className="review-no-evidence">No exact evidence passage was returned. The statement cannot be treated as source-confirmed.</p>}
    {onOpen && passages.length > 0 && <p className="review-source-access">The source revision and access are checked again when the reviewer saves.</p>}
  </>;
}

export default function ReviewInbox({ api, authError, refreshKey=0, inspect, onInspectMemory, onOpenSphere }) {
  const [items, setItems] = useState([]);
  const [selected, setSelected] = useState('');
  const [detail, setDetail] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [canReview, setCanReview] = useState(false);
  const [confirm, setConfirm] = useState(null);
  const [rejectReason, setRejectReason] = useState('');
  const [notice, setNotice] = useState('');
  const [sourceProposals, setSourceProposals] = useState([]);
  const [supportChanges, setSupportChanges] = useState([]);
  const [supportChangesTruncated, setSupportChangesTruncated] = useState(false);
  const [duplicateGroups, setDuplicateGroups] = useState([]);
  const [duplicateRulesVersion, setDuplicateRulesVersion] = useState('');
  const [duplicateReviewError, setDuplicateReviewError] = useState('');
  const [selectedDuplicateGroupId, setSelectedDuplicateGroupId] = useState('');
  const [duplicateConfirmation, setDuplicateConfirmation] = useState(null);
  const [sourceReviewError, setSourceReviewError] = useState('');
  const [selectedSourceId, setSelectedSourceId] = useState('');
  const [selectedSupportChangeId, setSelectedSupportChangeId] = useState('');
  const [sourceConfirmation, setSourceConfirmation] = useState(null);
  const [sourceVisibility, setSourceVisibility] = useState('private');
  const [canManageSources, setCanManageSources] = useState(false);
  const [queueFresh,setQueueFresh] = useState(false);
  const [queueLoaded,setQueueLoaded] = useState(false);
  const queueLoadedRef=useRef(false);
  const [queueType,setQueueType] = useState('all');
  const [proposalFilter,setProposalFilter] = useState('');
  const [selectedProposalIds,setSelectedProposalIds] = useState(() => new Set());
  const [navigationAnnouncement, setNavigationAnnouncement] = useState('');
  const [mobilePane, setMobilePane] = useState('queue');
  const [decisionReceipts, setDecisionReceipts] = useState([]);
  const queueItemsRef = useRef(null);
  const queueScrollTopRef = useRef(0);
  const queuePanelRef = useRef(null);
  const detailPanelRef = useRef(null);
  const authErrorRef = useRef(authError);
  authErrorRef.current = authError;

  const clearReceiptsAfterAccessDenial = useCallback(cause => {
    if (cause?.status === 401 || cause?.status === 403) {
      setDecisionReceipts([]);setItems([]);setSelected('');setDetail(null);setSourceProposals([]);
      setSupportChanges([]);setSupportChangesTruncated(false);setDuplicateGroups([]);
      setSelectedSourceId('');setSelectedSupportChangeId('');setSelectedDuplicateGroupId('');
      setSelectedProposalIds(new Set());setCanReview(false);setCanManageSources(false);
      setQueueFresh(false);setQueueLoaded(false);setSourceConfirmation(null);setDuplicateConfirmation(null);
      setConfirm(null);setRejectReason('');setSourceVisibility('private');
    }
  }, []);

  const load = useCallback(async () => {
    const isFirstQueueLoad=!queueLoadedRef.current;
    setBusy(true);
    setQueueFresh(false);
    setError('');
    setSourceReviewError('');
    setDuplicateReviewError('');
    const [settings, candidates, knowledge, proposals, duplicates] = await Promise.allSettled([
      api('settings'),
      api('review', { operation: 'candidate_list', args: { status: 'pending', limit: 50 } }),
      api('knowledge', { operation: 'knowledge_status', args: {} }),
      api('knowledge', { operation: 'source_memory_list', args: { state: 'pending' } }),
      api('review', { operation: 'candidate_duplicate_groups', args: { limit: 50, scan_limit: 200 } }),
    ]);
    const accessDenial=[settings,candidates,knowledge,proposals,duplicates].find(result=>
      result.status==='rejected'&&(result.reason?.status===401||result.reason?.status===403));
    if(accessDenial){
      clearReceiptsAfterAccessDenial(accessDenial.reason);
      setError(accessDenial.reason?.message||'Review access is unavailable.');setBusy(false);
      if(accessDenial.reason?.status===401)authErrorRef.current?.(accessDenial.reason);
      return;
    }
    try {
      if (settings.status === 'rejected') throw settings.reason;
      if (candidates.status === 'rejected') throw candidates.reason;
      const candidateRows = rowsOf(candidates.value);
      setItems(candidateRows);
      setQueueFresh(true);
      setQueueLoaded(true);
      setCanReview(false);
      if (knowledge.status === 'fulfilled') {
        const capabilities = knowledge.value.capabilities || {};
        const allowed = knowledge.value.can_manage === true
          && (typeof capabilities.can_review === 'boolean' ? capabilities.can_review : true);
        setCanReview(allowed);
        setCanManageSources(allowed);
      } else {
        setCanReview(false);
        setCanManageSources(false);
      }
      if (proposals.status === 'fulfilled') {
        const next = rowsOf(proposals.value);
        const changes = Array.isArray(proposals.value.support_changes) ? proposals.value.support_changes : [];
        setSourceProposals(next);
        setSupportChanges(changes);
        setSupportChangesTruncated(proposals.value.support_changes_truncated === true);
        setSelectedSupportChangeId(current => current && changes.some(row => row.change_id === current)
          ? current : '');
        setSelectedSourceId(current => current && next.some(row => String(proposalId(row)) === current)
          ? current : isFirstQueueLoad&&next.length?String(proposalId(next[0])||''):'' );
      } else {
        setSourceProposals([]);
        setSupportChanges([]);
        setSupportChangesTruncated(false);
        setSelectedSupportChangeId('');
        setSelectedSourceId('');
        setSourceReviewError(proposals.reason?.message || 'Source proposal list is unavailable.');
      }
      if (duplicates.status === 'fulfilled') {
        setDuplicateGroups(Array.isArray(duplicates.value.groups) ? duplicates.value.groups : []);
        setDuplicateRulesVersion(String(duplicates.value.rules_version || ''));
        setSelectedDuplicateGroupId(current => current && duplicates.value.groups?.some(group => group.group_id === current)
          ? current : '');
      } else {
        setDuplicateGroups([]);
        setSelectedDuplicateGroupId('');
        setDuplicateReviewError(duplicates.reason?.message || 'Duplicate review groups are unavailable.');
      }
      queueLoadedRef.current=true;
    } catch (cause) {
      setError(cause?.message || 'Review queue is unavailable.');
      clearReceiptsAfterAccessDenial(cause);
      if (cause?.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
    }
  }, [api, clearReceiptsAfterAccessDenial]);

  useEffect(() => { load(); }, [load,refreshKey]);
  useEffect(() => {
    if (selected || selectedSourceId || selectedSupportChangeId || selectedDuplicateGroupId) {
      setMobilePane('detail');
    }
  }, [selected, selectedSourceId, selectedSupportChangeId, selectedDuplicateGroupId]);
  useEffect(() => {
    if (!window.matchMedia('(max-width: 850px)').matches) return;
    if (mobilePane === 'detail') {
      queueScrollTopRef.current = queueItemsRef.current?.scrollTop || queueScrollTopRef.current;
      detailPanelRef.current?.focus();
      return;
    }
    if (queueItemsRef.current) queueItemsRef.current.scrollTop = queueScrollTopRef.current;
    const selectedCard = queuePanelRef.current?.querySelector('.review-item[aria-current="true"]');
    (selectedCard || queuePanelRef.current)?.focus();
  }, [mobilePane]);
  useEffect(() => {
    if (!selected || items.some(row => String(row.id) === selected)) return;
    setSelected('');setDetail(null);
    setNotice('The selected candidate is no longer in the refreshed queue; its decision controls were cleared.');
  },[items,selected]);
  useEffect(()=>{
    if(selectedSourceId&&!sourceProposals.some(row=>String(proposalId(row))===selectedSourceId)){
      setSelectedSourceId('');setNotice('The selected source proposal is no longer in the refreshed queue.');
    }
    setSelectedProposalIds(current=>new Set([...current].filter(id=>sourceProposals.some(row=>String(proposalId(row))===id))));
  },[sourceProposals,selectedSourceId]);
  useEffect(()=>{
    if(selectedSupportChangeId&&!supportChanges.some(row=>row.change_id===selectedSupportChangeId)){
      setSelectedSupportChangeId('');setNotice('The selected source-support notice is no longer in the refreshed queue.');
    }
  },[supportChanges,selectedSupportChangeId]);
  useEffect(()=>{
    if(selectedDuplicateGroupId&&!duplicateGroups.some(row=>row.group_id===selectedDuplicateGroupId)){
      setSelectedDuplicateGroupId('');setNotice('The selected duplicate group is no longer in the refreshed queue.');
    }
  },[duplicateGroups,selectedDuplicateGroupId]);

  async function inspectCandidate(row) {
    setSelected(String(row.id));
    setSelectedSourceId('');
    setSelectedSupportChangeId('');
    setSelectedDuplicateGroupId('');
    setDetail(null);
    setError('');
    setBusy(true);
    try {
      const [candidateDetail, evidence, consentCurrent] = await Promise.all([
        api('review', { operation: 'candidate_inspect', args: { id: row.id } }),
        api('review', { operation: 'candidate_explain', args: { id: row.id } }),
        api('review', { operation: 'capture_consent_inspect', args: {} }),
      ]);
      setDetail({ ...candidateDetail, review_evidence: { ...evidence, consent_current: consentCurrent } });
    } catch (cause) {
      setError(cause.message);
      clearReceiptsAfterAccessDenial(cause);
      if (cause.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
    }
  }

  async function inspectDuplicateMember(id) {
    setBusy(true);
    setError('');
    setSelectedDuplicateGroupId('');
    setSelectedSourceId('');
    setSelectedSupportChangeId('');
    setSelected(id);
    setDetail(null);
    try {
      const [candidateDetail, evidence] = await Promise.all([
        api('review', { operation: 'candidate_inspect', args: { id } }),
        api('review', { operation: 'candidate_explain', args: { id } }),
      ]);
      setDetail({ ...candidateDetail, review_evidence: evidence });
    } catch (cause) {
      setError(cause.message);
      clearReceiptsAfterAccessDenial(cause);
      if (cause.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
    }
  }

  async function dismissDuplicateGroup(group) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const response = await api('review', { operation: 'candidate_duplicate_dismiss', args: {
        group_id: group.group_id,
        rules_version: duplicateRulesVersion,
        request_id: crypto.randomUUID(),
      } });
      setDecisionReceipts(current => [{ ...makeReviewDecisionReceipt('duplicate_dismiss', response), key: crypto.randomUUID() }, ...current].slice(0, 10));
      setNotice('This exact duplicate suggestion was dismissed. Candidate records and their review states were left unchanged.');
      setDuplicateConfirmation(null);
      await load();
    } catch (cause) {
      setError(cause.message);
      clearReceiptsAfterAccessDenial(cause);
      if (cause.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
    }
  }

  function selectSourceProposal(row) {
    setSelected('');
    setDetail(null);
    setError('');
    setSelectedSupportChangeId('');
    setSelectedDuplicateGroupId('');
    setSelectedSourceId(String(proposalId(row)));
  }

  async function reviewSourceProposal(row, decision) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const id = proposalId(row);
      const hash = row.evidence_hash;
      if (!id || !hash) throw new Error('This proposal lacks its stable ID or exact evidence hash; it cannot be reviewed.');
      const response = await api('knowledge', {
        operation: 'source_memory_review',
        args: {
          proposal_id: id,
          decision,
          evidence_hash: hash,
          visibility: decision === 'approve' ? sourceVisibility : 'private',
        },
      });
      setDecisionReceipts(current => [{ ...makeReviewDecisionReceipt(`source_${decision}`, response), key: crypto.randomUUID() }, ...current].slice(0, 10));
      setNotice(decision === 'approve'
        ? 'Source proposal approved after backend verification.'
        : 'Source proposal rejected after backend verification.');
      setSourceConfirmation(null);
      setSourceVisibility('private');
      await load();
    } catch (cause) {
      setError(cause.message);
      clearReceiptsAfterAccessDenial(cause);
      if (cause.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
    }
  }

  async function decideCandidate(kind) {
    if (!detail || !canReview) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const candidate = detail.candidate || detail;
      if (kind === 'approve') {
        const hash = detail.review_evidence?.statement_sha256;
        const inspectedHash = await statementHash(candidate.content);
        if (!hash || inspectedHash !== hash) throw new Error('The inspected statement hash does not match the source-bound review receipt. Approval is unavailable until exact content is returned again.');
        const response = await api('review', {
          operation: 'candidate_review_approve',
          args: { id: candidate.id, confirmed_content_sha256: hash, source: candidate.source, category: candidate.category },
        });
        setDecisionReceipts(current => [{ ...makeReviewDecisionReceipt('candidate_approve', response), key: crypto.randomUUID() }, ...current].slice(0, 10));
      } else {
        const reason = rejectReason.trim();
        if (!reason) throw new Error('A reason is required to reject this candidate.');
        const response = await api('review', {
          operation: 'candidate_reject',
          args: { id: candidate.id, error: reason },
        });
        setDecisionReceipts(current => [{ ...makeReviewDecisionReceipt('candidate_reject', response), key: crypto.randomUUID() }, ...current].slice(0, 10));
      }
      setNotice(kind === 'approve'
        ? 'Candidate approved and recorded by the review backend.'
        : 'Candidate rejected with the recorded review reason.');
      setSelected('');
      setDetail(null);
      await load();
    } catch (cause) {
      setError(cause.message);
      clearReceiptsAfterAccessDenial(cause);
      if (cause.status === 401) authErrorRef.current?.(cause);
    } finally {
      setBusy(false);
      setConfirm(null);
      setRejectReason('');
    }
  }

  const activeSource = sourceProposals.find(row => String(proposalId(row)) === selectedSourceId);
  const activeSupportChange = supportChanges.find(row => row.change_id === selectedSupportChangeId);
  const candidate = detail?.candidate || detail;
  const candidateSource = [detail?.source, detail?.evidence, detail?.source_evidence]
    .find(value => value && typeof value === 'object')
    || detail?.review_evidence?.explanation || {};
  const sourceSpans = candidateSource?.spans || detail?.review_evidence?.spans || [];
  const candidateStatement = candidate?.content || candidate?.proposal || candidate?.statement;
  const activeDuplicateGroup = duplicateGroups.find(group => group.group_id === selectedDuplicateGroupId);
  const inspectMemory=onInspectMemory||inspect;
  const total = sourceProposals.length + supportChanges.length + items.length + duplicateGroups.length;
  const queueCounts={source:sourceProposals.length,support:supportChanges.length,candidate:items.length,duplicate:duplicateGroups.length};
  const visibleProposals=sourceProposals.filter(row=>{
    if(!proposalFilter.trim())return true;
    const needle=proposalFilter.trim().toLocaleLowerCase();
    return `${row.title||''} ${sourceNameOf(row)||''} ${proposalStatement(row)||''}`.toLocaleLowerCase().includes(needle);
  });
  const sourceGroups=new Map();
  visibleProposals.forEach((row,index)=>{
    const binding=sourceGroupOf(row);
    const key=binding?`binding:${binding.key}`:`unbound:${proposalId(row)||index}`;
    if(!sourceGroups.has(key))sourceGroups.set(key,{binding,rows:[]});
    sourceGroups.get(key).rows.push(row);
  });
  const visibleQueues={
    source:queueType==='all'||queueType==='source',
    support:queueType==='all'||queueType==='support',
    candidate:queueType==='all'||queueType==='candidate',
    duplicate:queueType==='all'||queueType==='duplicate',
  };
  const visibleMarkedProposals=visibleProposals.filter(row=>selectedProposalIds.has(String(proposalId(row))));
  const reviewQueue = [
    ...sourceProposals.map((row, index) => {
      const id = String(proposalId(row) || `source-${index}`);
      return {
        kind: 'Source proposal',
        queue: 'source',
        title: announcementText(row.title || sourceNameOf(row) || proposalStatement(row), 'Untitled proposal'),
        selected: selectedSourceId === id,
        select: () => selectSourceProposal(row),
      };
    }),
    ...supportChanges.map(change => ({
      kind: 'Source support change',
        queue: 'support',
      title: 'Previously approved memory support changed',
      selected: selectedSupportChangeId === change.change_id,
      select: () => {
        setSelected(''); setDetail(null); setSelectedSourceId('');
        setSelectedDuplicateGroupId(''); setSelectedSupportChangeId(change.change_id);
      },
    })),
    ...items.map(item => ({
      kind: 'Candidate proposal',
        queue: 'candidate',
      title: announcementText(item.title || item.content, 'Untitled proposal'),
      selected: selected === String(item.id),
      select: () => inspectCandidate(item),
    })),
    ...duplicateGroups.map(group => ({
      kind: 'Duplicate group',
        queue: 'duplicate',
      title: `Possible duplicate · ${group.members.length} candidates`,
      selected: selectedDuplicateGroupId === group.group_id,
      select: () => {
        setSelected(''); setDetail(null); setSelectedSourceId('');
        setSelectedSupportChangeId(''); setSelectedDuplicateGroupId(group.group_id);
      },
    })),
  ];
  const visibleReviewQueue=reviewQueue.filter(entry=>visibleQueues[entry.queue]);
  const selectedQueueIndex = visibleReviewQueue.findIndex(entry => entry.selected);
  const queueUnavailable = busy || Boolean(error || sourceReviewError || duplicateReviewError);
  const canMovePrevious = !queueUnavailable && selectedQueueIndex > 0;
  const canMoveNext = !queueUnavailable && selectedQueueIndex >= 0 && selectedQueueIndex < visibleReviewQueue.length - 1;

  function moveReviewSelection(offset) {
    const nextIndex = selectedQueueIndex + offset;
    if (queueUnavailable || selectedQueueIndex < 0 || nextIndex < 0 || nextIndex >= visibleReviewQueue.length) return;
    const next = visibleReviewQueue[nextIndex];
    next.select();
    setNavigationAnnouncement(`${next.kind} selected: ${next.title}. Item ${nextIndex + 1} of ${visibleReviewQueue.length}.`);
  }

  return <div className="review-inbox">
    {error && <div role="alert" className="error">{error}</div>}
    {queueLoaded&&!queueFresh&&<p className="review-queue-permission" role="status">The latest queue refresh failed or is still pending. Previous rows may be stale; review decisions are disabled until the current queue is confirmed.</p>}
    {decisionReceipts.length > 0 && <section className="review-decision-receipts" aria-label="Recent review decision receipts">
      <div className="review-decision-receipts-heading"><div><h2>Recent decision receipts</h2><p>These are fields returned by completed review actions. They do not establish that a statement is correct.</p></div></div>
      {decisionReceipts.map(receipt => <article className="review-decision-receipt" key={receipt.key}>
        <h3>{receipt.actionLabel}</h3>
        <dl>
          <div><dt>{receipt.itemKind}</dt><dd>{text(receipt.itemId, 'Unavailable in response')}</dd></div>
          <div><dt>Backend outcome</dt><dd>{text(receipt.outcome, 'Unavailable in response')}</dd></div>
          <div><dt>Receipt identifier</dt><dd>{text(receipt.receiptId, 'Unavailable in response')}</dd></div>
          <div><dt>Recorded time</dt><dd>{text(receipt.recordedAt, 'Unavailable in response')}</dd></div>
        </dl>
      </article>)}
    </section>}
    {notice && <div role="status" className="integration-notice">{notice}</div>}

    <div className="review-inbox-layout" data-mobile-pane={mobilePane} onClickCapture={event=>{
      if(event.target.closest('.review-item')&&queueItemsRef.current){queueScrollTopRef.current=queueItemsRef.current.scrollTop;}
    }}>
      <nav className="review-mobile-pane-tabs" aria-label="Review panes">
        <button type="button" aria-pressed={mobilePane === 'queue'} onClick={() => setMobilePane('queue')}>Review queue</button>
        <button type="button" aria-pressed={mobilePane === 'detail'} onClick={() => setMobilePane('detail')}>Review details</button>
      </nav>
      <span className="review-sr-only" role="status" aria-live="polite" aria-atomic="true">{navigationAnnouncement}</span>
      <section className="panel review-inbox-queue" aria-label="Pending review queue" tabIndex={-1} ref={queuePanelRef}>
        <div className="review-queue-heading">
          <h2>Pending review <span>·</span> {total} returned rows</h2>
          <p>Grouped by queue type. Each group preserves its response order; no cross-queue chronology is inferred.</p>
        </div>
        <div className="review-queue-type-filters" role="group" aria-label="Filter review queue by type">
          {[['all','All returned',total],['source','Document proposals',queueCounts.source],['support','Source changes',queueCounts.support],['candidate','Conversation proposals',queueCounts.candidate],['duplicate','Duplicate groups',queueCounts.duplicate]].map(([key,label,count])=><button type="button" key={key} aria-pressed={queueType===key} onClick={()=>setQueueType(key)}>{label} <span>{count} returned</span></button>)}
        </div>
        <p className="review-queue-completeness">Counts describe rows returned by this request only. Server-wide totals and further pages are not reported by every queue.</p>
        <div className="review-queue-navigation" role="group" aria-label="Keyboard review navigation">
          <button type="button" disabled={!canMovePrevious} onClick={() => moveReviewSelection(-1)}>Previous item</button>
          <button type="button" disabled={!canMoveNext} onClick={() => moveReviewSelection(1)}>Next item</button>
        </div>
        {sourceReviewError && <p className="error" role="alert">{sourceReviewError}</p>}
        {duplicateReviewError && <p className="error" role="alert">{duplicateReviewError}</p>}
        {supportChangesTruncated && <p className="review-queue-permission" role="status">Showing the first bounded page of source-support changes. Additional notices remain outside this page.</p>}
        {busy && !sourceProposals.length && !supportChanges.length && !items.length && !duplicateGroups.length && <p className="muted small" role="status">Loading review queue…</p>}
        {!busy && !sourceProposals.length && !supportChanges.length && !items.length && !duplicateGroups.length && !sourceReviewError
          && <p className="review-queue-empty">No pending proposals were returned for this identity.</p>}
        <div className="review-queue-items" ref={queueItemsRef} onScroll={event=>{queueScrollTopRef.current=event.currentTarget.scrollTop;}}>
          {visibleQueues.source&&<section className="review-queue-group" aria-label="Document proposals returned">
            <h3>Document-derived proposals <span>{sourceProposals.length} returned</span></h3>
            <label className="review-proposal-filter">Filter these proposals<input value={proposalFilter} onChange={event=>setProposalFilter(event.target.value.slice(0,160))} maxLength={160} placeholder="Filter title, source name, or statement" /></label>
            <p className="review-queue-completeness">{visibleMarkedProposals.length} marked in this view · {selectedProposalIds.size-visibleMarkedProposals.length} marked outside this filter · {visibleProposals.length-visibleMarkedProposals.length} other proposals shown</p>
            {sourceGroups.size===0&&<p className="review-queue-empty">No returned document proposals match this filter.</p>}
            {[...sourceGroups.entries()].map(([groupKey,group])=>{
              const first=group.rows[0],name=sourceNameOf(first),evidence=evidenceRows(first)[0],citation=citationOf(evidence);
              const bindingText=group.binding?`Source ${group.binding.bindings.length>1?'set':'context'} · ${text(name,'Source title not reported')} · revision ${text(evidence?.revision_id??citation.revision,'Not reported')}`:'Source/document/revision identity unavailable; this proposal is kept separate.';
              return <section className="review-source-group" key={groupKey} aria-label={bindingText}>
                <h4>{bindingText}</h4><p>{group.rows.length} proposal{group.rows.length===1?'':'s'} in this exact source context</p>
                {group.rows.map((row,index)=>{
                  const id=String(proposalId(row)||`${groupKey}-${index}`),marked=selectedProposalIds.has(id),isSelected=selectedSourceId===id;
                  const date=row.created_at||row.captured_at;
                  return <div className="review-source-proposal-row" key={id}>
                    <label><input type="checkbox" checked={marked} onChange={()=>setSelectedProposalIds(current=>{const next=new Set(current);if(next.has(id))next.delete(id);else next.add(id);return next})}/> Mark</label>
                    <button type="button" className={`review-item source-proposal-card ${isSelected?'selected':''}`} aria-current={isSelected?'true':undefined} disabled={busy} onClick={()=>selectSourceProposal(row)}>
                      <b>{text(row.title||proposalStatement(row),'Untitled proposal')}</b>
                      <small>{text(row.source_type||row.provider||'Document')} · {text(name,'Source not reported')}</small>
                      <span>{text(row.status||row.state,'Pending review')} · {date?`captured ${text(date)}`:'time not reported'}</span>
                    </button>
                  </div>;
                })}
              </section>;
            })}
          </section>}
          {visibleQueues.support&&supportChanges.length>0&&<section className="review-queue-group"><h3>Source-support changes <span>{supportChanges.length} returned</span></h3>{supportChanges.map(change => <button
            type="button"
            className={`review-item support-change-card ${selectedSupportChangeId === change.change_id ? 'selected' : ''}`}
            key={change.change_id}
            aria-current={selectedSupportChangeId === change.change_id ? 'true' : undefined}
            disabled={busy}
            onClick={() => { setSelected(''); setDetail(null); setSelectedSourceId(''); setSelectedDuplicateGroupId(''); setSelectedSupportChangeId(change.change_id); }}
          >
            <b>Source support changed</b>
            <small>{change.status === 'source_withdrawn' ? 'Source evidence withdrawn' : `${text(change.old_revision)} → ${text(change.new_revision)}`}</small>
            <span>Review candidate · {change.created_at||change.detected_at?`reported ${text(change.created_at||change.detected_at)}`:'time not reported'} · no memory changed</span>
          </button>)}</section>}
          {visibleQueues.candidate&&items.length>0&&<section className="review-queue-group"><h3>Conversation proposals <span>{items.length} returned</span></h3>{items.map(item => <button
            type="button"
            className={`review-item ${selected === String(item.id) ? 'selected' : ''}`}
            key={item.id}
            aria-current={selected === String(item.id) ? 'true' : undefined}
            disabled={busy}
            onClick={() => inspectCandidate(item)}
          >
            <b>{text(item.title || item.content, 'Untitled proposal')}</b>
            <small>{text(item.source_type || item.provenance?.source_type, 'Conversation')} · {text(item.source || item.provenance?.source, 'Source unavailable')}</small>
            <span>Pending · {item.created_at||item.captured_at?`captured ${text(item.created_at||item.captured_at)}`:'time not reported'} · not available as durable memory</span>
          </button>)}</section>}
          {visibleQueues.duplicate&&duplicateGroups.length>0&&<section className="review-queue-group"><h3>Duplicate groups <span>{duplicateGroups.length} returned</span></h3>{duplicateGroups.map(group => <button
            type="button"
            className={`review-item duplicate-review-card ${selectedDuplicateGroupId === group.group_id ? 'selected' : ''}`}
            key={group.group_id}
            aria-current={selectedDuplicateGroupId === group.group_id ? 'true' : undefined}
            disabled={busy}
            onClick={() => { setSelected(''); setDetail(null); setSelectedSourceId(''); setSelectedSupportChangeId(''); setSelectedDuplicateGroupId(group.group_id); }}
          >
            <b>Possible duplicate · {group.members.length} candidates</b>
            <small>{group.reason} · exact statements still need review</small>
            <span>Review only · time not reported · no candidate changed</span>
          </button>)}</section>}
        </div>
        {!canManageSources && sourceProposals.length > 0
          && <p className="review-queue-permission">Source proposal decisions require the separately authorized source reviewer capability.</p>}
      </section>

      <section className="panel review-inbox-detail" aria-label="Proposal review" tabIndex={-1} ref={detailPanelRef}>
        <button className="review-mobile-back" type="button" onClick={() => setMobilePane('queue')}>Back to review queue</button>
        {activeSupportChange ? <>
          <div className="review-detail-status"><span className="review-status-badge">Unresolved source support change</span><span>Review only · no automatic correction</span></div>
          <h2>Previously approved memory support changed</h2>
          <p className="review-memory-context">A source revision or access state changed after this memory was approved. Its source support is no longer current. Compare the exact old and current bindings before taking any separate review action. This notice does not change the memory or contact the source provider.</p>
          <div className="review-confirmation-facts">
            <ReviewState label="Memory ID" value={activeSupportChange.memory_id}/>
            <ReviewState label="Statement SHA-256" value={activeSupportChange.statement_sha256}/>
            <ReviewState label="Source ID" value={activeSupportChange.source_id}/>
            <ReviewState label="Document ID" value={activeSupportChange.document_id}/>
            <ReviewState label="Previous revision" value={activeSupportChange.old_revision}/>
            <ReviewState label="Previous revision ID" value={activeSupportChange.old_revision_id}/>
            <ReviewState label="Previous document SHA-256" value={activeSupportChange.old_document_hash}/>
            <ReviewState label="Previous support SHA-256" value={activeSupportChange.old_support_hash}/>
            <ReviewState label="Current revision" value={activeSupportChange.new_revision}/>
            <ReviewState label="Current revision ID" value={activeSupportChange.new_revision_id}/>
            <ReviewState label="Current document SHA-256" value={activeSupportChange.new_document_hash}/>
            <ReviewState label="Notice ID" value={activeSupportChange.change_id}/>
          </div>
          <div className="review-inbox-actions"><button type="button" disabled={!inspectMemory||typeof activeSupportChange.memory_id!=='string'||!activeSupportChange.memory_id} onClick={()=>inspectMemory(activeSupportChange.memory_id,{sequence:{kind:'review-support-change',ids:[activeSupportChange.memory_id]},returnContext:{kind:'review-support-change',changeId:activeSupportChange.change_id}})}>Inspect affected memory</button></div>
          <p className="review-queue-permission">The notice is derived from currently authorized source and memory metadata. It contains hashes and identifiers, not source text or a correction action.</p>
        </> : activeDuplicateGroup ? <>
          <div className="review-detail-status"><span className="review-status-badge">Duplicate review suggestion</span><span>{activeDuplicateGroup.reason} · {activeDuplicateGroup.assessment}</span></div>
          <h2>Review this exact candidate group</h2>
          <p className="review-memory-context">This conservative lexical match is a review hint, not a merge or an authority decision. Open each candidate to compare its source. Dismissing hides only this exact membership and statement-hash set; it does not edit, reject, approve, or delete candidates.</p>
          <div className="review-confirmation-facts"><ReviewState label="Rules version" value={duplicateRulesVersion}/><ReviewState label="Group hash" value={activeDuplicateGroup.group_id}/></div>
          <ul className="duplicate-review-members">{activeDuplicateGroup.members.map(member => <li key={member.candidate_id}>
            <code>{member.candidate_id}</code><small>SHA-256 {member.statement_sha256}</small>
            <span>{member.provenance_status === 'immutable_source_receipt' ? 'Captured source receipt available' : 'Unlinked candidate · no source receipt'}</span>
            <button type="button" disabled={busy} onClick={() => inspectDuplicateMember(member.candidate_id)}>Inspect candidate and source</button>
          </li>)}</ul>
          <div className="review-inbox-actions"><button type="button" disabled={busy || !queueFresh || !canReview} onClick={() => setDuplicateConfirmation(activeDuplicateGroup)}>Dismiss this exact group</button><button type="button" disabled={busy} onClick={() => setSelectedDuplicateGroupId('')}>Keep for review</button></div>
          {!canReview && <p className="review-inbox-permission">Dismissal requires the separately authorized review capability.</p>}
        </> : activeSource ? <>
          <div className="review-detail-status">
            <span className="review-status-badge">Pending proposal</span>
            <span>{activeSource.created_at || activeSource.captured_at ? `Captured ${text(activeSource.created_at || activeSource.captured_at)}` : 'Source-derived proposal'}</span>
          </div>
          <h2 className="review-source-title">{text(activeSource.title || sourceNameOf(activeSource), 'Source proposal')}</h2>
          <div className="review-evidence-grid">
            <article className="review-source-card">
              <p className="eyebrow">EXACT SOURCE PASSAGE</p>
              <SourcePassages row={activeSource} />
            </article>
            <article className="review-memory-card">
              <p className="eyebrow">PROPOSED MEMORY</p>
              <p className="review-memory-category">Category: {text(activeSource.category)}</p>
              <blockquote>{text(proposalStatement(activeSource), 'No proposal statement returned.')}</blockquote>
              <span className="review-status-badge">Awaiting review</span>
              <p className="review-memory-context">Proposed from the selected passage. Confirm that it is supported and useful beyond this single query.</p>
              <p className="review-memory-scope">Saved privately by default. Workspace sharing requires your confirmation and current access to every cited passage.</p>
            </article>
          </div>
          <section className="review-confirmation-check">
            <h3>Review the statement and its scope</h3>
            <p>Confirm the exact statement and source revision before saving. A rejected or pending proposal is not a durable fact.</p>
            <div className="review-confirmation-facts">
              <ReviewState label="Source revision" value={sourceRevisionOf(activeSource)} />
              <ReviewState label="Evidence hash" value={activeSource.evidence_hash} />
            </div>
          </section>
          <div className="review-inbox-actions">
            <button type="button" disabled={!canManageSources || !queueFresh || busy || !activeSource.evidence_hash} onClick={() => setSourceConfirmation({ row: activeSource, decision: 'reject' })}>Reject proposal</button>
            <button type="button" className="primary" disabled={!canManageSources || !queueFresh || busy || !activeSource.evidence_hash} onClick={() => { setSourceVisibility('private'); setSourceConfirmation({ row: activeSource, decision: 'approve' }); }}>Review &amp; save memory</button>
            <button type="button" disabled={busy} onClick={() => setSelectedSourceId('')}>Keep pending</button>
          </div>
          <p className="review-action-note">After approval: cite this source, link it in the memory atlas, and flag it when the source changes.</p>
        </> : candidate ? <>
          <div className="review-detail-heading">
            <div>
              <p className="eyebrow">CONVERSATION PROPOSAL</p>
              <h2>Proposal and source</h2>
              <p className="muted small">Review the source revision, exact passage, and proposed text.</p>
            </div>
            <span className="review-status-badge">Pending</span>
          </div>
          <div className="review-timing">Captured {text(candidate.created_at || candidate.captured_at)} · candidate <code>{text(candidate.id)}</code></div>
          <div className="review-evidence-grid">
            <article className="review-source-card">
              <p className="eyebrow">SOURCE EVIDENCE</p>
              <h3>{text(candidateSource.document_name || candidateSource.path || candidateSource.file_path || candidateSource.title || candidate.source)}</h3>
              <blockquote>{text(candidateSource.excerpt || candidateSource.content || candidateSource.text || detail.source_excerpt, 'Exact source passage unavailable.')}</blockquote>
              {sourceSpans.map((span, index) => <blockquote className="candidate-source-span" key={index}>{text(span.excerpt, 'No exact excerpt returned.')}</blockquote>)}
              {detail?.review_evidence?.abstention_reason && <p className="review-no-evidence">Source explanation unavailable: {text(detail.review_evidence.abstention_reason)}. The review screen will not infer a passage.</p>}
              <dl className="source-facts">
                <dt>Revision</dt><dd>{text(candidateSource.revision || candidateSource.commit || candidate.source_revision)}</dd>
                <dt>Location</dt><dd>{text(candidateSource.location || candidateSource.page || candidateSource.line_range || candidateSource.lines)}</dd>
                <dt>Source ID</dt><dd>{text(candidateSource.source_id || candidateSource.id)}</dd>
              <dt>Source content SHA-256</dt><dd>{text(detail?.review_evidence?.source_content_sha256 || candidateSource.content_sha256)}</dd>
              <dt>Statement SHA-256</dt><dd>{text(detail?.review_evidence?.statement_sha256)}</dd>
              </dl>
            </article>
            <article className="review-memory-card">
              <p className="eyebrow">PROPOSED MEMORY</p>
              <p className="review-memory-category">Category: {text(candidate.category)}</p>
              <blockquote>{text(candidateStatement, 'The backend returned no proposal text.')}</blockquote>
              <div className="review-candidate-facts">
                <ReviewState label="Source readable" value={candidateSource.readable} />
                <ReviewState label="Revision current" value={candidateSource.current} />
                <ReviewState label="Content hash" value={candidateSource.content_sha256 || candidate.content_sha256} />
                <ReviewState label="Scope" value={candidateSource.scope || candidate.scope} />
                <ReviewState label="Source content SHA-256" value={detail?.review_evidence?.source_content_sha256} />
                <ReviewState label="Statement SHA-256" value={detail?.review_evidence?.statement_sha256} />
                <ReviewState label="Consent at capture" value={consentSummary(detail?.review_evidence?.consent_at_capture, 'Not reported by the source receipt')} />
                <ReviewState label="Consent now" value={consentSummary(detail?.review_evidence?.consent_current, 'Current consent could not be verified')} />
              </div>
            </article>
          </div>
          <section className="review-confirmation-check">
            <h3>Before approving</h3>
            <p>The backend must confirm the exact source revision and content hash during approval. Similarity or a timestamp alone does not confirm a statement.</p>
          </section>
          <p className="review-inbox-permission">{canReview
            ? 'Separate review capability is active. Each decision is sent with the currently inspected candidate.'
            : 'Read-only review session. Sign in with the separate admin credential in Settings to approve or reject.'}</p>
          <div className="review-inbox-actions">
            <button type="button" disabled={!canReview || !queueFresh || busy} onClick={() => { setRejectReason(''); setConfirm('reject'); }}>Reject proposal</button>
            <button
              type="button"
              className="primary"
              disabled={!canReview || !queueFresh || busy || !candidate.content || !detail.review_evidence?.source_turn_id || !detail.review_evidence?.statement_sha256 || (!sourceSpans.length && !candidateSource.content && !candidateSource.excerpt)}
              onClick={() => setConfirm('approve')}
            >Approve reviewed statement</button>
          </div>
        </> : <div className="review-detail-empty">
          <h2>Proposal and source</h2>
          <p className="muted">Select a pending proposal to inspect its statement and evidence.</p>
        </div>}
      </section>
    </div>

    {confirm && <ConfirmDialog
      title={confirm === 'approve' ? 'Approve this reviewed statement?' : 'Reject this proposal?'}
      description={confirm === 'approve'
        ? 'This records the exact statement after the backend validates its source revision and review hash.'
        : 'Record a reason against this exact pending candidate. The source evidence and other candidates will not be changed.'}
      dangerous={confirm === 'reject'}
      busy={busy}
      confirmDisabled={confirm === 'reject' && !rejectReason.trim()}
      confirmLabel={confirm === 'approve' ? 'Confirm approval' : 'Confirm rejection'}
      onCancel={() => { setConfirm(null); setRejectReason(''); }}
      onConfirm={() => decideCandidate(confirm)}
    ><blockquote>{text(candidateStatement)}</blockquote>{confirm === 'reject' && <label className="candidate-rejection-reason">Reason for rejection<textarea aria-label="Reason for rejection" value={rejectReason} onChange={event => setRejectReason(event.target.value.slice(0, 500))} maxLength={500} rows={4} placeholder="Explain why this candidate should not be approved." aria-describedby="candidate-rejection-hint"/><small id="candidate-rejection-hint">Required · {rejectReason.length}/500</small></label>}</ConfirmDialog>}

    {sourceConfirmation && <ConfirmDialog
      title={sourceConfirmation.decision === 'approve' ? 'Save this reviewed memory?' : 'Reject this source proposal?'}
      description={sourceConfirmation.decision === 'approve'
        ? 'The statement, cited source revision, and access scope are bound to this approval.'
        : 'The backend records this rejection against the exact source evidence hash.'}
      dangerous={sourceConfirmation.decision === 'reject'}
      busy={busy}
      confirmLabel={sourceConfirmation.decision === 'approve' ? 'Save reviewed memory' : 'Confirm rejection'}
      onCancel={() => setSourceConfirmation(null)}
      onConfirm={() => reviewSourceProposal(sourceConfirmation.row, sourceConfirmation.decision)}
    >
      <section className="review-confirm-statement">
        <h3>Memory statement</h3>
        <p>{text(proposalStatement(sourceConfirmation.row), 'No proposal statement returned.')}</p>
        <span className="review-status-badge">Ready for your review</span>
      </section>
      <section className="review-confirm-source">
        <h3>Supporting source</h3>
        <p>{text(sourceNameOf(sourceConfirmation.row), 'Source not reported')} · revision {text(sourceRevisionOf(sourceConfirmation.row))}</p>
        <SourcePassages row={sourceConfirmation.row} />
      </section>
      {sourceConfirmation.decision === 'approve' && <section className="review-confirm-scope">
        <h3>Confirm before saving</h3>
        <p>Confirm the exact statement, source revision, and memory visibility before saving.</p>
        <fieldset className="memory-visibility">
          <legend>Memory visibility</legend>
          <label><input type="radio" name="source-memory-visibility" value="private" checked={sourceVisibility === 'private'} onChange={() => setSourceVisibility('private')}/> Keep this memory private</label>
          <label><input type="radio" name="source-memory-visibility" value="workspace" checked={sourceVisibility === 'workspace'} onChange={() => setSourceVisibility('workspace')}/> Share with agents in this workspace</label>
          <p className="muted small">Workspace visibility requires that agents in the workspace can currently access every cited source passage. Private is selected by default.</p>
        </fieldset>
      </section>}
    </ConfirmDialog>}

    {duplicateConfirmation && <ConfirmDialog
      title="Dismiss this exact duplicate group?"
      description="The decision is bound to the current rules version, exact member IDs, and statement hashes. Candidate state, source evidence, and durable memories will not change. A changed statement or group must be reviewed again."
      busy={busy}
      confirmLabel="Dismiss exact group"
      onCancel={() => setDuplicateConfirmation(null)}
      onConfirm={() => dismissDuplicateGroup(duplicateConfirmation)}
    ><ul className="duplicate-review-confirm-list">{duplicateConfirmation.members.map(member => <li key={member.candidate_id}><code>{member.candidate_id}</code><small>SHA-256 {member.statement_sha256}</small></li>)}</ul></ConfirmDialog>}
  </div>;
}
