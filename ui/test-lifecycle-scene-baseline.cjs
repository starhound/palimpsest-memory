const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const suppliedGallery = process.env.PALIMPSEST_LIFECYCLE_BASELINE_DIR;
const gallery = suppliedGallery || path.join(__dirname, 'reviews/lifecycle-scenes-307');
// The approved review images are not part of the public source snapshot.
// An explicitly supplied or partially present gallery must still pass every check.
if (!suppliedGallery && !fs.existsSync(gallery)) {
  console.log('SKIP optional approved lifecycle image integrity check: review gallery not shipped.');
  process.exit(0);
}
const expectedNames = [
  'desktop-empty.png', 'desktop-error.png', 'desktop-loading.png',
  'desktop-partial.png', 'desktop-reduced-motion.png', 'desktop-revoked.png',
  'mobile-empty.png', 'mobile-error.png', 'mobile-loading.png',
  'mobile-partial.png', 'mobile-reduced-motion.png', 'mobile-revoked.png',
].sort();

function validate(imageDir, manifest, baseline, candidate) {
  assert.equal(manifest.version, 'lifecycle-scene-baseline-v1');
  assert.equal(manifest.approved, true);
  assert.equal(manifest.baseline_locked, true);
  assert.deepEqual(manifest.approval, {
    explicit_user_message: 'Approve these baselines',
    date: '2026-11-06',
    timezone: 'America/New_York',
    scope: {
      description: 'The exact 12 desktop/mobile lifecycle scene PNGs listed below.',
      image_count: 12,
      images: expectedNames,
    },
  });
  assert.equal(baseline.schema, 'lifecycle-scene-baseline-sha256-v1');
  assert.equal(baseline.approved, true);
  assert.equal(baseline.baseline_locked, true);
  assert.deepEqual(baseline.approval, manifest.approval);
  assert.equal(candidate.schema, 'lifecycle-scene-content-v1');
  assert.equal(candidate.approved, false);
  assert.equal(candidate.baseline_locked, false);
  assert.deepEqual(candidate.files, baseline.files);
  assert.deepEqual(Object.keys(baseline.files).sort(), expectedNames);
  const sceneNames = manifest.results.flatMap(group => group.scenes.map(scene => scene.image)).sort();
  assert.deepEqual(sceneNames, expectedNames);
  assert.equal(manifest.results.length, 2);
  assert.deepEqual(manifest.results.map(group => group.viewport.name).sort(), ['desktop', 'mobile']);
  assert.deepEqual(fs.readdirSync(imageDir).filter(name => name.endsWith('.png')).sort(), expectedNames);
  for (const name of expectedNames) {
    const file = path.join(imageDir, name);
    const info = fs.lstatSync(file);
    assert.ok(info.isFile() && !info.isSymbolicLink(), `${name} must be a regular file`);
    const digest = crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
    assert.equal(digest, baseline.files[name], `${name} differs from the locked SHA-256`);
  }
}

const manifest = JSON.parse(fs.readFileSync(path.join(gallery, 'manifest.json'), 'utf8'));
const baseline = JSON.parse(fs.readFileSync(path.join(gallery, 'baseline-sha256.json'), 'utf8'));
const candidate = JSON.parse(fs.readFileSync(path.join(gallery, 'candidate-sha256.json'), 'utf8'));
validate(gallery, manifest, baseline, candidate);

// Exercise refusal cases only in disposable copies; never alter the approved baseline.
const temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'lifecycle-scene-baseline-'));
try {
  const copy = (name, dir) => fs.copyFileSync(path.join(gallery, name), path.join(dir, name));
  const copiedImages = path.join(temporary, 'tampered');
  fs.mkdirSync(copiedImages);
  for (const name of expectedNames) copy(name, copiedImages);
  fs.writeFileSync(path.join(copiedImages, expectedNames[0]), Buffer.from('tampered'));
  assert.throws(() => validate(copiedImages, manifest, baseline, candidate), /locked SHA-256/);

  const missingImages = path.join(temporary, 'missing');
  fs.mkdirSync(missingImages);
  for (const name of expectedNames.slice(1)) copy(name, missingImages);
  assert.throws(() => validate(missingImages, manifest, baseline, candidate));
  assert.throws(() => validate(gallery, { ...manifest, approved: false }, baseline, candidate));
} finally {
  fs.rmSync(temporary, { recursive: true, force: true });
}

console.log('Verified the approved 12-image lifecycle baseline metadata and SHA-256 integrity.');
