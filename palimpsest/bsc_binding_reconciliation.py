"""Explicit bounded reconciliation; filesystem operator access, not tenant auth."""

from contextlib import nullcontext

from .bsc_source_binding import _present


def reconcile_bindings(
    store,
    expected_database_id,
    projection_ids,
    *,
    apply=False,
    actor=None,
    request_id=None,
):
    """Preview or atomically retire exact orphans. Replay is historical, not live absence.

    The CLI owns its transaction. Internal callers joining an outer transaction
    must commit it before treating the returned receipt as durable.
    """
    if type(apply) is not bool:
        raise ValueError("apply must be boolean")
    if apply and (store.read_only or not store._existing_only):
        raise ValueError("existing-only writable Store required")
    if apply and any(
        not isinstance(v, str)
        or not v.strip()
        or len(v) > 128
        or any(ord(c) < 32 or ord(c) == 127 for c in v)
        for v in (actor, request_id)
    ):
        raise ValueError("explicit actor and request identity required")
    if not apply and (actor is not None or request_id is not None):
        raise ValueError("actor and request identity only apply to writes")
    if not apply and not store.read_only:
        raise ValueError("read-only Store required for preview")
    if (
        not isinstance(expected_database_id, str)
        or not 1 <= len(expected_database_id) <= 128
    ):
        raise ValueError("expected database identity required")
    if not isinstance(projection_ids, list) or not 1 <= len(projection_ids) <= 100:
        raise ValueError("between 1 and 100 explicit targets required")
    if any(not isinstance(i, str) or not 1 <= len(i) <= 512 for i in projection_ids):
        raise ValueError("invalid target")
    ids = sorted(set(projection_ids))
    context = store.transaction() if apply else store.read_session()
    with (
        context,
        (
            nullcontext(store._transaction_state.connection)
            if apply
            else store._connection()
        ) as db,
    ):
        identity = db.execute(
            "SELECT value FROM schema_meta WHERE key='database_id'"
        ).fetchone()[0]
        if identity != expected_database_id:
            raise ValueError("database identity mismatch")
        operation = "bsc_reconcile_bindings"
        payload = {
            "version": "bsc-binding-reconciliation-v1",
            "database_id": identity,
            "namespace": store.namespace,
            "workspace": store.workspace,
            "actor": actor,
            "projection_ids": ids,
        }
        db.execute(
            "SELECT id,namespace,workspace,memory_id FROM bsc_projections LIMIT 0"
        )
        present = _present(db)
        if apply:
            idem = store._check_idempotency(db, operation, payload, request_id)
            if isinstance(idem, dict):
                return idem
        rows = []
        for ident in ids:
            row = (
                db.execute(
                    "SELECT database_id,memory_id FROM bsc_source_bindings_v1 "
                    "WHERE projection_id=? AND namespace=? AND workspace=?",
                    (ident, store.namespace, store.workspace),
                ).fetchone()
                if present
                else None
            )
            projection = db.execute(
                "SELECT namespace,workspace,memory_id FROM bsc_projections WHERE id=?",
                (ident,),
            ).fetchone()
            state = (
                "absent"
                if row is None
                else "ambiguous"
                if row["database_id"] != identity
                else "orphan"
                if projection is None
                else "retained"
                if tuple(projection)
                == (store.namespace, store.workspace, row["memory_id"])
                else "ambiguous"
            )
            rows.append({"projection_id": ident, "classification": state})
        result = {
            "version": "bsc-binding-reconciliation-v1",
            "database_id": identity,
            "namespace": store.namespace,
            "workspace": store.workspace,
            "binding_table": "present" if present else "absent",
            "dry_run": True,
            "rows": rows,
            "would_delete_count": sum(r["classification"] == "orphan" for r in rows),
            "deleted_count": 0,
            "selection_scope": "explicit_ids_only",
        }
        if not apply:
            return result
        # BEGIN IMMEDIATE precedes schema/identity/selection reads. No preview
        # grants write authority: recheck every explicit target in this lock.
        if any(row["classification"] != "orphan" for row in rows):
            raise ValueError("all selected bindings must be exact owned orphans")
        for ident in ids:
            deleted = db.execute(
                "DELETE FROM bsc_source_bindings_v1 WHERE projection_id=? AND database_id=? "
                "AND namespace=? AND workspace=? AND NOT EXISTS "
                "(SELECT 1 FROM bsc_projections WHERE id=?)",
                (ident, identity, store.namespace, store.workspace, ident),
            )
            if deleted.rowcount != 1:
                raise ValueError("orphan retirement not retained")
        result.update(
            dry_run=False,
            deleted_count=len(ids),
            absence_verified=True,
            request_id=request_id,
            actor=actor,
            receipt_scope="original_transaction",
        )
        store._save_idempotent_result(db, request_id, operation, idem, result)
        store.audit_event(
            request_id,
            actor,
            operation,
            "bsc_source_bindings_v1",
            "success",
            {"policy_version": result["version"], "deleted_count": len(ids)},
        )
        # Check AFTER every mutation/receipt/audit hook, not after each DELETE.
        for ident in ids:
            if (
                db.execute(
                    "SELECT 1 FROM bsc_source_bindings_v1 WHERE projection_id=?",
                    (ident,),
                ).fetchone()
                is not None
                or db.execute(
                    "SELECT 1 FROM bsc_projections WHERE id=?", (ident,)
                ).fetchone()
                is not None
            ):
                raise ValueError("orphan retirement not retained")
        receipt = store._check_idempotency(db, operation, payload, request_id)
        if receipt != result:
            raise ValueError("orphan retirement receipt not retained")
        return result
