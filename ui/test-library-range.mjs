import test from 'node:test';
import assert from 'node:assert/strict';
import {formatLibraryPageRange,libraryPageRange} from './src/library-range.mjs';

const response=(page,total,rows,pageSize=25)=>({page,page_size:pageSize,total,items:Array.from({length:rows},(_,index)=>({id:`r${index}`}))});

test('range uses the successful page response and actual returned row count',()=>{
  assert.deepEqual(libraryPageRange(response(1,73,25)),{kind:'range',start:1,end:25,total:73,rows:25,page:1,pageSize:25});
  assert.equal(formatLibraryPageRange(response(2,73,25)).range,'Showing 26–50 of 73 active records');
  assert.equal(formatLibraryPageRange(response(3,73,23)).range,'Showing 51–73 of 73 active records');
  assert.equal(libraryPageRange(response(2,73,25),{page:1,pageSize:25}).kind,'unavailable');
});

test('zero is distinct from absent, invalid, or inconsistent totals',()=>{
  assert.equal(formatLibraryPageRange(response(1,0,0)).range,'0 active records · no item range');
  for(const total of [undefined,null,-1,'73',Infinity,Number.MAX_SAFE_INTEGER+1])
    assert.equal(libraryPageRange({...response(1,73,2),total}).kind,'unavailable');
  assert.equal(formatLibraryPageRange({...response(1,73,2),total:undefined}).range,'Range unavailable · valid total not reported');
  assert.equal(libraryPageRange(response(4,73,2)).kind,'unavailable');
  assert.equal(libraryPageRange(response(1,73,0)).kind,'unavailable');
  assert.equal(libraryPageRange(response(1,10,11,25)).kind,'unavailable');
  assert.equal(libraryPageRange({...response(1,0,1)}).kind,'unavailable');
});
