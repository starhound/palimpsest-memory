import {citationTargetFromPassage} from './knowledge-reader.mjs';
const hasId=value=>typeof value==='string'&&value.trim().length>0;

function inspectableCitation(document){
 if(!document||!hasId(document.source_id)||!hasId(document.document_id)||!hasId(document.revision_id)||!Array.isArray(document.chunks))return false;
 return document.chunks.some(chunk=>{
  const citation=chunk?.citation;
  return Boolean(citationTargetFromPassage({...chunk,source_id:document.source_id,document_id:document.document_id}))&&chunk.revision_id===document.revision_id&&hasId(chunk?.content_hash)&&citation?.source_id===document.source_id&&citation?.document_id===document.document_id&&hasId(citation?.path||citation?.document||citation?.title);
 });
}

export function firstSourceChecklist({accounts=[],sources=[],sourcesReported=false,sourcesTruncated=null,selectedDocument=null,proposalCount=null}={}){
 const activeSources=(Array.isArray(sources)?sources:[]).filter(source=>hasId(source?.source_id||source?.id)&&source?.state==='active');
 const connected=Array.isArray(accounts)&&accounts.some(account=>account?.state==='connected');
 const localSource=activeSources.some(source=>source.provider==='local');
 const scopeKnown=sourcesReported===true&&sourcesTruncated===false;
 const documentCountsKnown=scopeKnown&&activeSources.every(source=>Number.isSafeInteger(source.documents)&&source.documents>=0);
 const documentCount=documentCountsKnown?activeSources.reduce((sum,source)=>sum+source.documents,0):null;
 return Object.freeze({
  accessReady:connected||localSource,
  scopeKnown,
  selectedSources:scopeKnown?activeSources.length:null,
  documentCount,
  citationInspected:inspectableCitation(selectedDocument),
  pendingProposals:Number.isSafeInteger(proposalCount)&&proposalCount>=0?proposalCount:null,
 });
}
