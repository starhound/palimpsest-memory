import test from 'node:test';
import assert from 'node:assert/strict';
import {ANY_LOCAL_FILTER,LOCAL_SEARCH_FILTERS,UNREPORTED_LOCAL_FILTER,emptyLocalSearchFilters,hasLocalSearchFilters,localSearchFilterOptions,visibleLocalSearchIndexes} from './local-search-filters.mjs';

const rows=[
 {category:'service',stale_status:'current',provenance_status:'verified',rank:1},
 {category:'gateway',stale_status:'current',provenance_status:'verified',rank:4},
 {category:'gateway',provenance_status:'verified',rank:7},
 {category:'service',stale_status:'current',provenance_status:null,rank:9},
];

test('local options are derived from returned rows and preserve unknown metadata separately',()=>{
 const category=localSearchFilterOptions(rows,LOCAL_SEARCH_FILTERS[0]);
 assert.deepEqual(category.map(option=>option.label),['service','gateway']);
 const freshness=localSearchFilterOptions(rows,LOCAL_SEARCH_FILTERS[1]);
 assert.deepEqual(freshness.map(option=>option.label),['Current policy label','Not reported or unsupported']);
 assert.equal(localSearchFilterOptions([{category:'<img>'}],LOCAL_SEARCH_FILTERS[0])[0].label,'<img>');
});

test('filters preserve original indexes and rank order while matching exact returned fields',()=>{
 const filters=emptyLocalSearchFilters();
 filters.category=localSearchFilterOptions(rows,LOCAL_SEARCH_FILTERS[0]).find(option=>option.label==='gateway').value;
 assert.deepEqual(visibleLocalSearchIndexes(rows,filters),[1,2]);
 filters.stale_status=localSearchFilterOptions(rows,LOCAL_SEARCH_FILTERS[1]).find(option=>option.label==='Current policy label').value;
 assert.deepEqual(visibleLocalSearchIndexes(rows,filters),[1]);
 filters.provenance_status=UNREPORTED_LOCAL_FILTER;
 assert.deepEqual(visibleLocalSearchIndexes(rows,filters),[]);
 assert.equal(hasLocalSearchFilters(filters),true);
 assert.equal(emptyLocalSearchFilters().category,ANY_LOCAL_FILTER);
});
