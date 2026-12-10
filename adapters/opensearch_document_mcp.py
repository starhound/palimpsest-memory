"""Registration contract for authenticated OpenSearch source/document MCP reads."""
from __future__ import annotations

from dataclasses import asdict
from functools import partial, wraps
from typing import Any


def _source_id(value):
    if (not isinstance(value, str) or not value or len(value) > 256
            or "\x00" in value or any(ord(char) < 32 for char in value)):
        raise ValueError("invalid configured source id")
    return value


def _document_id(value):
    if (not isinstance(value, str) or not value or len(value) > 1024
            or "\x00" in value or any(ord(char) < 32 for char in value)):
        raise ValueError("invalid document id")
    return value


def _check_declared_source(result, source_id):
    declared = result.get("source_id")
    if not isinstance(declared, str) or declared != source_id:
        raise RuntimeError("invalid ACL document response source binding")


class OpenSearchDocumentMCPRegistration:
    """Register ACL-checked document reads against operator-configured sources.

    ``resolve_source(principal, source_id)`` is an application-owned grant check.
    It must return an opaque configured source handle (or raise PermissionError),
    never caller-provided paths, refs, credentials, or ACLs. ``read_documents`` and
    ``read_document`` are the application's current ACL-aware reader and must
    enforce visibility and withdrawal against authoritative OpenSearch state.
    Both readers must return a top-level ``source_id`` matching the authorized source.
    """

    def __init__(self, resolve_source, read_documents, read_document, current_principal):
        for callback, label in (
            (resolve_source, "source grant resolver"),
            (read_documents, "document list reader"),
            (read_document, "document reader"),
            (current_principal, "current-principal resolver"),
        ):
            if not callable(callback):
                raise TypeError(f"{label} must be callable")
        self.resolve_source = resolve_source
        self.read_documents = read_documents
        self.read_document = read_document
        self.current_principal = current_principal

    def _authorized_source(self, source_id):
        principal = self.current_principal()
        if principal is None:
            raise PermissionError("authenticated principal required")
        source_id = _source_id(source_id)
        source = self.resolve_source(principal, source_id)
        if source is None:
            raise PermissionError("source is not configured or granted")
        return principal, source, source_id

    def register(self, server, *, invoke=None, read_sync_status=None, read_sync_history=None):
        """Register current document reads and explicitly enabled Git sync reads.

        The authenticated principal is obtained per invocation, not captured at
        registration. Handlers authorize the configured source before calling
        the reader. The tool schemas intentionally expose no path, ref,
        credential, principal, workspace, or ACL arguments.
        """
        def source_documents(source_id: str) -> dict[str, Any]:
            """List current, visible documents for an authorized source."""
            principal, source, source_id = self._authorized_source(source_id)
            result = self.read_documents(principal, source)
            if not isinstance(result, dict) or not isinstance(result.get("documents"), list):
                raise RuntimeError("invalid ACL document-list response")
            _check_declared_source(result, source_id)
            return result

        def source_document(source_id: str, document_id: str) -> dict[str, Any]:
            """Read one current document after source and document ACL checks."""
            principal, source, source_id = self._authorized_source(source_id)
            result = self.read_document(principal, source, _document_id(document_id))
            if not isinstance(result, dict):
                raise RuntimeError("invalid ACL document response")
            _check_declared_source(result, source_id)
            return result

        def wrap(reader, runner):
            @wraps(reader)
            async def bounded(*args, **kwargs):
                return await runner(partial(reader, *args, **kwargs))

            return bounded

        readers = [source_documents, source_document]
        if read_sync_status is not None:
            def source_sync_status(source_id: str) -> dict[str, Any]:
                """Read the current confirmed Git target for a source granted to this writer."""
                principal, _, source_id = self._authorized_source(source_id)
                return read_sync_status(principal, source_id)

            readers.append(source_sync_status)
        tools = {reader.__name__: server.tool()(reader if invoke is None else wrap(reader, invoke))
                 for reader in readers}
        if read_sync_history is not None:
            from mcp.types import ToolAnnotations

            def source_sync_history(source_id: str) -> dict[str, Any]:
                """Read retained confirmed Git sync plan receipts in order, not live document state."""
                principal, _, source_id = self._authorized_source(source_id)
                completed = read_sync_history(principal, source_id)
                return {"source_id": source_id, "completed": [asdict(receipt) for receipt in completed]}

            handler = source_sync_history if invoke is None else wrap(source_sync_history, invoke)
            annotations = ToolAnnotations.model_validate({"readOnlyHint": True})
            tools["source_sync_history"] = server.tool(annotations=annotations)(handler)
        return tools


def register_opensearch_document_tools(
    server, *, resolve_source, read_documents, read_document, current_principal, invoke=None,
    read_sync_status=None, read_sync_history=None,
):
    """Explicit app/CLI integration hook for authenticated OpenSearch readers.

    The application and CLI are separate registration surfaces: each must call
    this function with its own request-scoped ``current_principal`` resolver,
    source-grant resolver, and authoritative ACL readers. This module deliberately
    does not discover either surface, authenticate tokens itself, open SQLite, or
    access OpenSearch directly. The supplied document readers must perform current-state
    filtering so withdrawn documents disappear on the next request. The optional
    history reader must enforce the write-capable grant and exact journal binding.
    """
    return OpenSearchDocumentMCPRegistration(
        resolve_source, read_documents, read_document, current_principal
    ).register(server, invoke=invoke, read_sync_status=read_sync_status, read_sync_history=read_sync_history)
