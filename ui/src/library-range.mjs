const positiveInteger=value=>Number.isSafeInteger(value)&&value>0;

/** Derive a page range only from fields returned together by one inventory response. */
export function libraryPageRange(response,expected={}){
  if(!response||!Array.isArray(response.items))return {kind:'unavailable',reason:'response'};
  const {page,page_size:pageSize,total,items}=response;
  if(!positiveInteger(page)||!positiveInteger(pageSize))return {kind:'unavailable',reason:'page'};
  if((expected.page!==undefined&&page!==expected.page)||(expected.pageSize!==undefined&&pageSize!==expected.pageSize))return {kind:'unavailable',reason:'mismatch'};
  if(!Number.isSafeInteger(total)||total<0)return {kind:'unavailable',reason:'total'};
  if(total===0)return items.length===0?{kind:'empty',total:0,rows:0}:{kind:'unavailable',reason:'mismatch'};
  if(!items.length)return {kind:'unavailable',reason:'mismatch'};
  const start=(page-1)*pageSize+1,end=start+items.length-1;
  if(!Number.isSafeInteger(start)||!Number.isSafeInteger(end)||start>total||end>total||items.length>pageSize)return {kind:'unavailable',reason:'mismatch'};
  return {kind:'range',start,end,total,rows:items.length,page,pageSize};
}

export function formatLibraryPageRange(response,expected){
  const range=libraryPageRange(response,expected);
  if(range.kind==='empty')return {range:'0 active records · no item range',detail:'The successful response returned 0 rows and reported a total of 0.'};
  if(range.kind==='range')return {range:`Showing ${range.start.toLocaleString()}–${range.end.toLocaleString()} of ${range.total.toLocaleString()} active records`,detail:`Returned ${range.rows} rows · total and page belong to the same successful response.`};
  if(range.reason==='total')return {range:'Range unavailable · valid total not reported',detail:'The response did not report a valid total, so no item range is shown.'};
  if(range.reason==='page')return {range:'Range unavailable · page details not reported',detail:'The response did not report valid page details, so no item range is shown.'};
  return {range:'Range unavailable · response values do not align',detail:'The returned page, rows, or total are inconsistent, so no item range is shown.'};
}
