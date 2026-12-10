"""Bridge one approved local Git source grant to document sync.

The adapter accepts an operator-approved repository alias, never a filesystem
path. It forwards only entries explicitly present in the native Git refresh;
absence from a delta is not interpreted as a deletion.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping

_OID_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PRINCIPAL_FIELDS = ("agent", "deployment", "workspace")


class LocalGitOpenSearchAdapter:
    """Feed an approved local Git refresh into a scoped sync boundary."""

    def __init__(self, repositories, document_sync, *, alias, namespace, workspace, source_id,
                 principal_scope):
        self.repositories = repositories
        self.document_sync = document_sync
        self.alias = self._scope_text(alias, "repository alias", 128)
        self.namespace = self._scope_text(namespace, "namespace", 128)
        self.workspace = self._scope_text(workspace, "workspace", 128)
        self.source_id = self._scope_text(source_id, "source id", 256)
        expected = {
            "namespace": self.namespace,
            "workspace": self.workspace,
            "source_id": self.source_id,
        }
        if getattr(document_sync, "scope", None) != expected:
            raise ValueError("document sync scope does not match granted source scope")
        self.principal_scope = self._principal(principal_scope)
        if self.principal_scope["workspace"] != self.workspace:
            raise ValueError("principal scope does not match granted source workspace")

    @staticmethod
    def _scope_text(value, field, maximum):
        if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
            raise ValueError(f"invalid {field}")
        return value

    def sync(self, *, principal, ref="HEAD", indexed_commit=None, event_commit=None,
             event_truncated=False, path_identities=None):
        """Refresh the configured alias and sync its explicit, principal-granted items."""
        grant = self._principal(principal)
        if grant != self.principal_scope:
            raise PermissionError("principal is outside the configured source grant")
        snapshot = self.repositories.refresh(
            self.alias,
            ref,
            indexed_commit=indexed_commit,
            event_commit=event_commit,
            event_truncated=event_truncated,
            acl_grants=[grant],
            path_identities=path_identities,
        )
        if (getattr(snapshot, "repository", None) != self.alias
                or not isinstance(getattr(snapshot, "target_commit", None), str)
                or not _OID_RE.fullmatch(snapshot.target_commit)
                or not isinstance(getattr(snapshot, "files", None), tuple)):
            raise ValueError("invalid approved local Git snapshot")

        principal_token = json.dumps(grant, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        items = []
        for record in snapshot.files:
            if not isinstance(record, dict):
                raise ValueError("invalid local Git snapshot item")
            external_id = record.get("external_id")
            revision = record.get("revision")
            acl = record.get("acl")
            deleted = record.get("deleted")
            if (not isinstance(external_id, str) or not external_id or "\x00" in external_id
                    or not isinstance(revision, str) or not revision
                    or type(deleted) is not bool or acl != [grant]
                    or record.get("source_key") != self.alias):
                raise ValueError("local Git item is outside its approved source grant")
            item = {
                "external_id": external_id,
                "revision": revision,
                "deleted": deleted,
                "acl": [principal_token],
            }
            if not deleted:
                item.update(
                    content=record.get("content"),
                    title=record.get("title"),
                    mime_type=record.get("mime_type"),
                    metadata=record.get("metadata", {}),
                )
            items.append(item)
        # The sync API is intentionally item-based: only explicit Git entries,
        # including explicit tombstones, are forwarded. Omitted paths stay untouched.
        return self.document_sync.sync(items, principal=principal_token)

    @staticmethod
    def _principal(principal):
        if not isinstance(principal, Mapping) or set(principal) != set(_PRINCIPAL_FIELDS):
            raise PermissionError("explicit agent, deployment and workspace principal required")
        grant = {}
        for field in _PRINCIPAL_FIELDS:
            value = principal[field]
            if not isinstance(value, str) or not value or len(value) > 256 or "\x00" in value:
                raise PermissionError("invalid source principal scope")
            grant[field] = value
        return grant
