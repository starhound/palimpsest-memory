import test from 'node:test';
import assert from 'node:assert/strict';
import {
  citationFragment,
  citationTargetFromPassage,
  exactPassageMatch,
  isCitationTarget,
  parseCitationFragment,
  passageAnchorId,
  reportedLocation,
} from './src/knowledge-reader.mjs';

const target = {
  source_id: '10000000-0000-4000-8000-000000000001',
  document_id: '20000000-0000-4000-8000-000000000002',
  chunk_id: '30000000-0000-4000-8000-000000000003',
  revision_id: '40000000-0000-4000-8000-000000000004',
  content_hash: 'a'.repeat(64),
};

test('citation fragment carries only opaque IDs, immutable revision ID and the chunk digest', () => {
  const fragment = citationFragment(target);
  assert.match(fragment, /^#\/integrations\/citation\?/);
  assert.deepEqual(parseCitationFragment(fragment), target);
  assert.equal(fragment.includes('provider/path'), false);
  assert.equal(parseCitationFragment(`${fragment}&label=private`), null);
  assert.equal(parseCitationFragment(`${fragment}&chunk_id=${target.chunk_id}`), null);
  assert.equal(parseCitationFragment(fragment.replace(target.revision_id, 'provider-delta-cursor')), null);
  assert.equal(isCitationTarget({...target, content_hash: 'not-a-hash'}), false);
});

test('passage targets bind result, active document and chunk by exact IDs/revision/chunk digest', () => {
  const item = {source_id: target.source_id, document_id: target.document_id, chunk_id: target.chunk_id,
    revision_id: target.revision_id, content_hash: target.content_hash,
    citation: {source_id: target.source_id, document_id: target.document_id,
      revision_id: target.revision_id, content_hash: target.content_hash}};
  assert.deepEqual(citationTargetFromPassage(item), target);
  const document = {source_id: target.source_id, document_id: target.document_id, revision_id: target.revision_id,
    content_hash: 'b'.repeat(64), chunks: [{chunk_id: target.chunk_id, revision_id: target.revision_id,
      content_hash: target.content_hash, content: 'Exact indexed passage'}]};
  assert.deepEqual(exactPassageMatch(document, target), {state: 'exact', chunk: document.chunks[0]});
  assert.equal(exactPassageMatch({...document, revision_id: '50000000-0000-4000-8000-000000000005'}, target).state, 'superseded');
  assert.equal(exactPassageMatch({...document, source_id: '60000000-0000-4000-8000-000000000006'}, target).state, 'unavailable');
  assert.equal(exactPassageMatch({...document, chunks: [{...document.chunks[0], content_hash: 'c'.repeat(64)}]}, target).state, 'unavailable');
  assert.equal(exactPassageMatch(null, target).state, 'unavailable');
  assert.equal(citationTargetFromPassage({...item, revision_id: undefined, citation: {...item.citation, revision_id: undefined}}), null);
});

test('stable passage anchors and source locations use only parser-reported coordinates', () => {
  assert.equal(passageAnchorId(target.chunk_id), `indexed-passage-${encodeURIComponent(target.chunk_id)}`);
  assert.equal(passageAnchorId('bad\nid'), null);
  assert.equal(reportedLocation({page: 3}), 'Page 3');
  assert.equal(reportedLocation({line_start: 7, line_end: 9}), 'Lines 7–9');
  assert.equal(reportedLocation({paragraph: 2}), 'Paragraph 2');
  assert.equal(reportedLocation({ordinal: 15}), null, 'chunk ordinal is not mislabeled as a source line or page');
});
