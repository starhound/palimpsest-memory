"""Authenticated MCP registration for scoped OpenSearch evidence operations."""
from __future__ import annotations

import hashlib
from functools import partial

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt


def _binding(authority, source_id: str) -> dict:
    """Resolve an active source from authority; never trust caller-supplied state."""
    row = authority.inspect(source_id)
    content = row.get("content")
    revision = row.get("revision")
    if (not isinstance(content, str) or type(revision) is not int or revision < 1
            or row.get("status") != "active" or row.get("id") != source_id
            or row.get("namespace") != authority.namespace
            or row.get("workspace") != authority.workspace):
        raise ValueError("authoritative source unavailable")
    return {"source_id": source_id,
            "source_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "source_version": str(revision)}


def _require_current(authority, source_id, source_hash, source_version):
    expected = {"source_id": source_id, "source_hash": source_hash,
                "source_version": source_version}
    if (not isinstance(source_hash, str) or len(source_hash) != 64
            or any(ch not in "0123456789abcdef" for ch in source_hash)
            or not isinstance(source_version, str) or not source_version.isdecimal()):
        raise ValueError("explicit authoritative source id, hash, and version required")
    current = _binding(authority, source_id)
    if current != expected:
        raise ValueError("authoritative source snapshot is stale or altered")
    return current


def register_provenance_tools(server, provenance, authority, *, invoke):
    """Register stable evidence tools; ``invoke`` enforces auth, role and audit."""
    if (provenance.namespace != authority.namespace
            or provenance.workspace != authority.workspace):
        raise ValueError("provenance and authority scopes must match")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_evidence_append(id: str, content: str, source: str, source_id: str,
                                     source_hash: str, source_version: str, request_id: str,
                                     provenance_data: dict | None = None) -> dict:
        """Append evidence only against the exact current authoritative memory revision."""
        binding = _require_current(authority, source_id, source_hash, source_version)
        result = await invoke(partial(provenance.append, id, content=content, source=source,
            source_id=source_id, provenance={**(provenance_data or {}),
                "source_hash": binding["source_hash"], "source_version": binding["source_version"]},
            request_id=request_id), write=True, operation="evidence_append")
        try:
            still_current = _binding(authority, source_id) == binding
        except (ValueError, RuntimeError):
            still_current = False
        if not still_current:
            raise ToolError("authoritative source changed; evidence withheld")
        return result

    def current_list(limit, after, include_ineligible):
        page = provenance.list(limit=limit, after=after, include_ineligible=include_ineligible)
        visible = []
        for item in page["results"]:
            row = provenance._verified_row(item["id"])
            payload = row["payload"]
            source_id = payload.get("source_id")
            saved = {"source_id": source_id,
                     "source_hash": payload.get("provenance", {}).get("source_hash"),
                     "source_version": payload.get("provenance", {}).get("source_version")}
            try:
                current = _binding(authority, source_id)
            except (ValueError, RuntimeError):
                continue
            if current == saved:
                visible.append(item)
        return {**page, "results": visible}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_evidence_list(limit: StrictInt = 50, after: str | None = None,
                                   include_ineligible: bool = False) -> dict:
        """List scoped evidence metadata only; evidence bodies and source locators are withheld."""
        return await invoke(partial(current_list, limit, after, include_ineligible),
                            operation="evidence_list")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_evidence_read(id: str, source_id: str, source_hash: str,
                                   source_version: str) -> dict:
        """Read an evidence body only for its exact current authoritative source revision."""
        binding = _require_current(authority, source_id, source_hash, source_version)
        result = await invoke(partial(provenance.read, id,
            authoritative_source=binding), write=True, operation="evidence_read")
        # Catch source replacement during the body read; do not return the snapshot.
        if _binding(authority, source_id) != binding:
            raise ToolError("authoritative source changed; evidence withheld")
        return result

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_evidence_revalidate(id: str, source_id: str, source_hash: str,
                                        source_version: str, request_id: str,
                                        source_ref: str | None = None) -> dict:
        """Revalidate only against the exact active authority ID/hash/revision tuple."""
        binding = _require_current(authority, source_id, source_hash, source_version)
        evidence = provenance.read(id)
        if evidence.get("source_id") != source_id:
            raise ValueError("evidence source id does not match authoritative source")
        result = await invoke(partial(provenance.stale_revalidate, id,
            source_ref=source_ref, source_hash=binding["source_hash"],
            source_version=binding["source_version"], request_id=request_id),
            write=True, operation="evidence_revalidate")
        if _binding(authority, source_id) != binding:
            raise ToolError("authoritative source changed; evidence remains suppressed")
        return result

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_evidence_verify() -> dict:
        """Verify scoped evidence records without returning their bodies."""
        return await invoke(provenance.verify, write=True, operation="evidence_verify")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_evidence_close(id: str, request_id: str) -> dict:
        """Close one evidence record; closed records are excluded from eligible lists."""
        return await invoke(partial(provenance.close, id, request_id=request_id),
                            write=True, operation="evidence_close")
