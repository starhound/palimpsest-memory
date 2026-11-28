import React,{useState}from'react';
import{firstSourceChecklist}from'./source-onboarding.mjs';
import'./source-onboarding.css';

function State({done,unknown}){return <span className="source-onboarding-state" data-state={done?'complete':unknown?'unknown':'pending'}>{done?'Complete':unknown?'Not reported':'To do'}</span>}

export default function SourceOnboardingChecklist({accounts,sources,sourcesReported,sourcesTruncated,selectedDocument,proposalCount,onConnect,onUpload,onSelectContent,onOpenSources,onInspectCitation,onReview}){
 const[dismissed,setDismissed]=useState(false),progress=firstSourceChecklist({accounts,sources,sourcesReported,sourcesTruncated,selectedDocument,proposalCount});
 if(dismissed)return <section className="source-onboarding-collapsed" aria-label="First source checklist"><span>First source checklist hidden for this view.</span><button type="button" onClick={()=>setDismissed(false)}>Show checklist</button></section>;
 const scopeUnknown=!progress.scopeKnown;
 const documentsUnknown=progress.documentCount===null;
 const citationUnknown=!selectedDocument;
 const optionalStatus=progress.pendingProposals===null?'Not reported':progress.pendingProposals?`${progress.pendingProposals} pending · optional`:'No pending proposals reported';
 return <section className="source-onboarding" aria-labelledby="source-onboarding-title" data-testid="source-onboarding-checklist">
  <div className="source-onboarding-heading"><div><p className="eyebrow">FIRST SOURCE</p><h2 id="source-onboarding-title">A short path to useful evidence</h2><p>Each step reflects returned account, source, document, or citation data. Connecting an account does not index content.</p></div><button type="button" aria-label="Hide first source checklist" onClick={()=>setDismissed(true)}>Hide</button></div>
  <ol className="source-onboarding-steps">
   <li><State done={progress.accessReady} unknown={!Array.isArray(accounts)}/><div><h3>Connect an account or choose local files</h3><p>{progress.accessReady?'A connected provider account or local source is available.':'No connected account or local source is confirmed yet.'}</p><div className="source-onboarding-actions"><button type="button" onClick={onConnect}>Choose a provider</button><button type="button" onClick={onUpload}>Choose local files</button></div></div></li>
   <li><State done={progress.scopeKnown&&progress.selectedSources>0} unknown={scopeUnknown}/><div><h3>Select content</h3><p>{scopeUnknown?'Selected source scope is not fully reported.':progress.selectedSources?`${progress.selectedSources} active selected source${progress.selectedSources===1?'':'s'} reported.`:'No attached content source is reported.'}</p><button type="button" onClick={onSelectContent}>Select account content</button></div></li>
   <li><State done={progress.documentCount!==null&&progress.documentCount>0} unknown={documentsUnknown}/><div><h3>Index documents</h3><p>{documentsUnknown?'An exact indexed-document count is not reported.':progress.documentCount?`${progress.documentCount} active indexed document${progress.documentCount===1?'':'s'} reported.`:'No indexed documents are reported yet.'} Indexing remains an explicit action.</p><button type="button" onClick={onOpenSources}>Review selected sources</button></div></li>
   <li><State done={progress.citationInspected} unknown={citationUnknown}/><div><h3>Inspect a citation</h3><p>{progress.citationInspected?'A returned citation is bound to its source, document, and revision.':citationUnknown?'No inspected document citation is currently reported.':'The selected document did not return a complete source and revision-bound citation.'}</p><button type="button" onClick={onInspectCitation}>Open an indexed document</button></div></li>
   <li className="source-onboarding-optional"><span className="source-onboarding-state" data-state="optional">Optional</span><div><h3>Review a memory proposal</h3><p>{optionalStatus}. Review never approves a proposal automatically; each decision is explicit.</p><button type="button" onClick={onReview}>Open review inbox</button></div></li>
  </ol>
 </section>;
}
