"""Explicit owner-scoped metadata registration; never index or read source files.

Adopts the e01de25 registration contract with operation-owned atomic custody.
Registration is a historical HEAD observation, not future ingestion authority.
"""

import hashlib
import os
import re
import uuid

from . import repository_registration_migration as migration
from .repository_observation import directory_identity, repository_head
from palimpsest.domains.storage.security import CredentialRegistry


def register(
    store, *, alias, path, expected_revision, confirmed, request_id, principal
):
    CredentialRegistry.require(principal, "admin", store.workspace)
    if not isinstance(alias, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", alias
    ):
        raise ValueError("invalid repository alias")
    if confirmed is not True:
        raise ValueError("explicit metadata registration confirmation required")
    if (
        not isinstance(path, str)
        or not 1 <= len(path) <= 4096
        or not os.path.isabs(path)
        or "\x00" in path
    ):
        raise ValueError("absolute literal repository directory required")
    if not isinstance(expected_revision, str) or not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", expected_revision
    ):
        raise ValueError("invalid expected repository revision")
    if not isinstance(request_id, str) or not re.fullmatch(
        r"[A-Za-z0-9-]{16,128}", request_id
    ):
        raise ValueError("explicit registration request identifier required")
    identity = hashlib.sha256(os.fsencode(path)).hexdigest()
    actor = (principal.agent, principal.deployment)
    payload = {
        "alias": alias,
        "path": path,
        "expected_revision": expected_revision,
        "confirmed": True,
        "namespace": store.namespace,
        "workspace": store.workspace,
        "actor": actor,
    }
    with store.transaction() as db:
        migration.preflight(db, allow_absent=True)
        idem = store._check_idempotency(
            db, "code_repository_register", payload, request_id
        )
        if isinstance(idem, dict):
            return idem
        try:
            before = directory_identity(path)
            revision = repository_head(path)
            if revision is None or revision != expected_revision:
                raise ValueError(
                    "repository HEAD changed or unavailable; preview again"
                )
            if directory_identity(path) != before:
                raise ValueError("repository identity changed; preview again")
        except PermissionError:
            raise PermissionError("repository directory unavailable") from None
        migration.initialize(store)
        scope = (store.namespace, store.workspace, *actor, alias)
        collision = db.execute(
            "SELECT repository_identity FROM repository_registrations "
            "WHERE namespace=? AND workspace=? AND agent=? AND deployment=? AND alias=? LIMIT 1",
            scope,
        ).fetchone()
        if collision is not None and collision["repository_identity"] != identity:
            raise ValueError("repository alias is already bound to another repository")
        found = db.execute(
            "SELECT id,created_at FROM repository_registrations WHERE namespace=? "
            "AND workspace=? AND agent=? AND deployment=? AND alias=? AND repository_identity=? AND revision=?",
            (*scope, identity, revision),
        ).fetchone()
        if found is None:
            registration_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO repository_registrations(id,namespace,workspace,agent,deployment,alias,repository_identity,revision) VALUES(?,?,?,?,?,?,?,?)",
                (registration_id, *scope, identity, revision),
            )
            found = db.execute(
                "SELECT id,created_at FROM repository_registrations WHERE id=?",
                (registration_id,),
            ).fetchone()
        result = {
            "version": "repository-registration-v1",
            "id": found["id"],
            "alias": alias,
            "revision": revision,
            "created_at": found["created_at"],
            "state": "registered_not_indexed",
            "indexing_performed": False,
            "revision_binding": "head-only",
            "dirty_worktree_bound": False,
        }
        try:
            store.audit_event(
                request_id,
                "/".join(actor),
                "code_repository_register",
                result["id"],
                "ok",
                details={"policy": "repository-registration-v1"},
            )
        except PermissionError:
            raise PermissionError("repository registration audit refused") from None
        except (ValueError, TypeError):
            raise ValueError("repository registration audit failed") from None
        store._save_idempotent_result(
            db, request_id, "code_repository_register", idem, result
        )
        return result
