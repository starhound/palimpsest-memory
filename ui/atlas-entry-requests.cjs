const assert = require('node:assert/strict');

// Entry may read BSC representations, but cannot silently expand its bounded scope.
function assertRepresentationReads(requests, mounts = 1) {
 const batches = requests.filter(request => request.path === 'atlas-representations');
 assert(batches.length <= 64 * mounts, 'entry representation requests stay within 512 records in eight-record batches per mount');
 for (const {body} of batches) {
  assert(body && typeof body === 'object');
  assert.deepEqual(Object.keys(body).sort(), ['fact_ids', 'snapshot']);
  assert.match(body.snapshot, /^[a-f0-9]{64}$/);
  assert(Array.isArray(body.fact_ids) && body.fact_ids.length > 0 && body.fact_ids.length <= 8);
  assert(body.fact_ids.every(id => typeof id === 'string' && id.length > 0));
  assert.equal(new Set(body.fact_ids).size, body.fact_ids.length);
 }
}
module.exports = {assertRepresentationReads};
