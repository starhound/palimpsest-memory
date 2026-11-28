"""Explicit provenance for synthetic positive retention/vector fixtures only.

Do not use for legacy-source, unknown-backend, or other negative fixtures.
Vector metadata compatibility is independent of source provenance eligibility.
"""


def bind_synthetic_write(store, row, backend):
    """A real first write to a new disposable target, before source repair.

    Never clear unknown_target or remove cleanup history. Repair must invalidate
    this write and the real cleanup worker must acknowledge its destination.
    """
    from palimpsest import vector_invalidation
    from palimpsest.vector_identity import identity
    target = backend.retention_identity()
    assert target and backend.get(row['id']) is None
    with store.transaction() as db:
        assert db.execute('SELECT 1 FROM forget_cleanup_jobs WHERE fact_id=?',
                          (row['id'],)).fetchone() is None
        vector_invalidation.enqueue(store, db, row['id'], target)
    backend.upsert(row['id'], [1., 0.], identity(row, 'synthetic-bootstrap-v1', 2))


def drain_repair(store, backend, principal=None):
    from palimpsest.research import ResearchLayer
    layer = ResearchLayer(store)
    layer.vector_store = backend
    assert layer.forget_cleanup_process(principal=principal)['pending'] == 0


def remember_verified(store, *args, backend=None, **kwargs):
    row = store.remember(*args, **kwargs)
    if backend is not None:
        bind_synthetic_write(store, row, backend)
    result = store.provenance_repair(row['id'], user_confirmed=True)
    assert result['repair_applied'] and result['classification'] == 'verified'
    if backend is not None:
        drain_repair(store, backend)
    return store.inspect(row['id'])


def assert_correction_bound(store, row, principal=None):
    """Binding guard for a Store.correct successor: NO fixture repair.

    Store.correct must attest the successor itself: classification verified and
    eligible, provenance_hash == sha256(NEW content) (never the parent's
    evidence hash), provenance_ref naming the correction event that recorded
    the same digest. Repairing it here would mask that product contract.
    """
    import hashlib
    new_hash = hashlib.sha256(row['content'].encode()).hexdigest()
    inspected = store.provenance_inspect(row['id'], principal=principal)
    assert inspected['classification'] == 'verified', inspected
    assert inspected['eligible'] and not inspected['repairable'], inspected
    persisted = store.inspect(row['id'], principal=principal)
    assert persisted['provenance_status'] == 'verified', persisted
    assert persisted['provenance_hash'] == new_hash, persisted
    assert persisted['provenance_ref'] == 'correction-event:' + row['correction_event_id'], persisted
    assert persisted['provenance_version'] == 'correction-lineage-v1', persisted
    with store._connection() as db:
        event = db.execute('SELECT * FROM correction_events WHERE event_id=?',
                           (row['correction_event_id'],)).fetchone()
        assert event is not None and event['new_fact_id'] == row['id'], row
        assert event['new_content_sha256'] == new_hash, dict(event)
        assert event['old_fact_id'] == row['parent_id'], dict(event)
    return persisted


def repair_verified(service, row, principal, backend=None):
    if backend is not None:
        bind_synthetic_write(service.store, row, backend)
    result = service.dispatch('provenance_repair', {
        'id': row['id'], 'user_confirmed': True,
    }, principal=principal)
    assert result['repair_applied'] and result['classification'] == 'verified'
    if backend is not None:
        drain_repair(service.store, backend, principal)
    return service.store.inspect(row['id'], principal=principal)
