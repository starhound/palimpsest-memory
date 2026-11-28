import assert from 'node:assert/strict';
import test from 'node:test';
import {aggregateStatusMessage,displayAggregate} from './src/project-aggregate-status.mjs';

test('exact project overview aggregates render their returned value', () => {
  assert.equal(displayAggregate(23,{status:'complete',exact:true}),'23');
  assert.equal(displayAggregate(0,{status:'complete',exact:true}),'0');
});

test('incomplete or null aggregates render unavailable, never zero', () => {
  assert.equal(displayAggregate(null,{status:'incomplete',exact:false,reason:'sql_step_limit'}),'Unavailable');
  assert.equal(displayAggregate(0,{status:'incomplete',exact:false,reason:'deadline'}),'Unavailable');
  assert.equal(aggregateStatusMessage('Graph totals',{status:'incomplete',reason:'sql_step_limit'}),
    'Graph totals unavailable because the SQL work budget reached.');
  assert.equal(aggregateStatusMessage('Language counts',{status:'incomplete',reason:'deadline'}),
    'Language counts unavailable because the time budget reached.');
});
