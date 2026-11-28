const MAX_ID_LENGTH=128;
const CONTROL=/[\u0000-\u001f\u007f]/g;

function safeText(value,max=200) {
 if(typeof value!=='string')return null;
 const text=value.replace(CONTROL,' ').replace(/\s+/g,' ').trim();
 return text&&text.length<=max?text:null;
}

function safeIds(results) {
 if(!Array.isArray(results))return [];
 return results.slice(0,20).flatMap(row=>{
  const id=safeText(row?.id,MAX_ID_LENGTH);
  return id?[id]:[];
 });
}

function reportedMethods(results) {
 if(!Array.isArray(results))return [];
 return [...new Set(results.slice(0,20).flatMap(row=>{
  const method=safeText(row?.retrieval_method,80);
  return method?[method]:[];
 }))];
}

function reportedScope(scope) {
 if(scope?.version!=='effective-search-scope-v1')return [];
 const fields=[];
 for(const [key,label] of [['namespace','Namespace'],['workspace','Workspace']]){
  const value=safeText(scope[key],120);
  if(value)fields.push(`${label}: ${value}`);
 }
 const coverage=Array.isArray(scope.workspace_coverage)
  ?scope.workspace_coverage.filter(value=>value==='authorized_workspace'||value==='same_namespace_global')
  :[];
 if(coverage.length)fields.push(`Workspace coverage: ${coverage.join(', ')}`);
 const visibility=scope.visibility_mode==='global_workspace_and_current_principal_owned'
  ?'Global, workspace, and current-principal-owned records':null;
 if(visibility)fields.push(`Visibility: ${visibility}`);
 return fields;
}

export function buildSearchReceipt(query,response) {
 const safeQuery=safeText(query);
 const results=Array.isArray(response?.results)?response.results.slice(0,20):[];
 const ids=safeIds(results),methods=reportedMethods(results);
 const lines=[
  'Palimpsest search receipt',
  `Query: ${safeQuery??'Not reported'}`,
  `Method: ${methods.length?methods.join(', '):'Not reported'}`,
  'Time: Not reported by the search response',
  `Result IDs returned: ${ids.length?ids.join(', '):'None reported'}`,
  `Returned rows: ${results.length}${results.length===20?' (at response cap; completeness not reported)':''}`,
  'Statement text: excluded',
  'Staleness: Not reported by the search response',
  ...reportedScope(response?.effective_search_scope),
 ];
 return lines.join('\n');
}

export function searchReceiptPreview(query,response) {
 const results=Array.isArray(response?.results)?response.results.slice(0,20):[];
 const methods=reportedMethods(results);
 return {
  query:safeText(query)??'Not reported',
  method:methods.length?methods.join(', '):'Not reported',
  ids:safeIds(results),
  atResponseCap:results.length===20,
  scope:reportedScope(response?.effective_search_scope),
 };
}
