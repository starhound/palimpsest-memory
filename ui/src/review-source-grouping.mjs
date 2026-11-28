// Grouping is allowed only when every cited passage carries exact source,
// document, and revision IDs. Titles and paths are display-only labels.
export function sourceGroupOf(proposal) {
  const evidence=Array.isArray(proposal?.evidence)?proposal.evidence
    :Array.isArray(proposal?.passages)?proposal.passages
      :Array.isArray(proposal?.citations)?proposal.citations:[];
  if(!evidence.length)return null;
  const bindings=[];
  for(const passage of evidence){
    const citation=passage?.citation??passage??{};
    const binding={
      source_id:citation.source_id??passage?.source_id,
      document_id:citation.document_id??passage?.document_id,
      revision_id:passage?.revision_id??citation.revision_id,
    };
    if(!Object.values(binding).every(value=>typeof value==='string'&&value.length>0))return null;
    bindings.push(binding);
  }
  const unique=[...new Map(bindings.map(binding=>[JSON.stringify(binding),binding])).values()]
    .sort((left,right)=>JSON.stringify(left).localeCompare(JSON.stringify(right)));
  return {key:JSON.stringify(unique),bindings:unique};
}
