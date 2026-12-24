"""Profile-scoped, read-only Hermes dashboard bridge for the Palimpsest authority.

The panel is a window onto the authority the active profile is already bound to:
it reads the same settings the provider uses (``authority.json`` or the catalog
environment configuration) and forwards a small, fixed set of read tools. It never
holds a credential of its own, never accepts an endpoint from the request, and
refuses to serve a profile that is not the one this dashboard runs for.
"""
from __future__ import annotations

import importlib
import math
import re
import sys
from datetime import datetime
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

router = APIRouter()

_LIBRARY_PAGE = 20
_SEARCH_LIMIT = 15
_MAX_QUERY = 512
_ID = re.compile(r"[a-f0-9]{32,64}\Z")
_SIGNALS = ("score", "embedding_score", "bsc_similarity", "entity_score")
_RANKS = ("lexical_rank", "semantic_rank")
_USAGE_OPERATIONS = ("prefetch", "search", "browse", "inspect", "remember", "correct", "forget")
_CONFLICT_LABELS = {
    "resolved": "Conflict resolved",
    "unresolved": "Conflicting memory under review",
    "conflict": "Conflicting memory under review",
    "resolved_alternative": "Superseded by a resolved alternative",
}
_MAX_REVISIONS = 20
_STALE_STATES = {"current", "superseded", "stale", "revalidated", "unverifiable", "unknown"}
_REVIEW_STATES = {"unreviewed", "approved", "rejected", "pending"}


def _text(value, limit):
    return value[:limit] if isinstance(value, str) else None


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return value if isinstance(value, float) and math.isfinite(value) else None


def _integer(value):
    return value if type(value) is int else None


def _choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else "unknown"


def _instant(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _conflict_label(status):
    """A human-readable conflict state; raw group identifiers never leave the server."""
    if not isinstance(status, str) or not status:
        return None
    return _CONFLICT_LABELS.get(status, "Conflict state recorded")


def _public_row(row) -> dict | None:
    """Field allowlist for one authorized row; every other key is dropped."""
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("content"), str):
        return None
    out = {"id": row["id"][:128], "content": row["content"][:8000]}
    for key, limit in (("category", 128), ("source", 256), ("updated_at", 64), ("retrieval_method", 128)):
        if _text(row.get(key), limit) is not None:
            out[key] = row[key][:limit]
    if _integer(row.get("revision")) is not None:
        out["revision"] = row["revision"]
    entities = row.get("entities")
    if isinstance(entities, list):
        out["entities"] = [e[:128] for e in entities if isinstance(e, str)][:32]
    for key in _SIGNALS:
        if _number(row.get(key)) is not None:
            out[key] = row[key]
    for key in _RANKS:
        if _integer(row.get(key)) is not None:
            out[key] = row[key]
    label = _conflict_label(row.get("conflict_status"))
    if label:
        out["conflict"] = label
    return out


def _public_rows(rows) -> list[dict]:
    return [item for item in (_public_row(row) for row in rows) if item] if isinstance(rows, list) else []


def _public_evidence(graph) -> dict | None:
    """Per-record evidence states only; no evidence identifiers, hashes or bodies."""
    if not isinstance(graph, dict) or not isinstance(graph.get("edges"), list):
        return None
    records: dict[str, list[dict]] = {}
    for edge in graph["edges"]:
        record = edge.get("record") if isinstance(edge, dict) else None
        evidence = edge.get("evidence") if isinstance(edge, dict) else None
        if not isinstance(record, dict) or not isinstance(evidence, dict) or not isinstance(record.get("id"), str):
            continue
        records.setdefault(record["id"][:128], []).append({
            "revision": _integer(record.get("revision")),
            "stale_status": _choice(evidence.get("stale_status"), _STALE_STATES),
            "review_status": _choice(evidence.get("review_status"), _REVIEW_STATES)})
    return {"records": records, "truncated": graph.get("truncated") is True}


def _public_page(data: dict) -> dict:
    out = {"results": _public_rows(data.get("results"))}
    if _integer(data.get("next_offset")) is not None:
        out["next_offset"] = data["next_offset"]
    for key in ("scope_count", "matched_count"):
        if _integer(data.get(key)) is not None:
            out[key] = data[key]
    return out


def _public_search(data: dict) -> dict:
    out = _public_page(data)
    out.pop("next_offset", None)
    status = data.get("retrieval_status")
    if status in {"supported", "insufficient_evidence"}:
        out["retrieval_status"] = status
    reason = data.get("abstention_reason")
    if reason in {"no_eligible_evidence"}:
        out["abstention_reason"] = reason
    as_of = data.get("as_of")
    if isinstance(as_of, str) and len(as_of) <= 64 and _instant(as_of) is not None:
        out["as_of"] = as_of
    evidence = _public_evidence(data.get("source_provenance"))
    if evidence is not None:
        out["evidence"] = evidence
    return out


def _public_health(data: dict) -> dict:
    out = {"status": data["status"]} if data.get("status") in {"ok", "degraded", "unavailable"} else {}
    if _integer(data.get("embedding_dimension")) is not None:
        out["embedding_dimension"] = data["embedding_dimension"]
    for key in ("browse_sources", "search_hybrid_page_prefetch", "temporal_evidence_references"):
        if data.get(key) is True:
            out[key] = True
    return out


def _public_usage(data: dict) -> dict:
    out = {"schema": _text(data.get("schema"), 64), "started_at": _text(data.get("started_at"), 64),
           "bucket_seconds": _integer(data.get("bucket_seconds")), "windows": {}}
    windows = data.get("windows") if isinstance(data.get("windows"), dict) else {}
    for name in ("last_hour", "last_24h", "since_start"):
        rows = windows.get(name)
        if not isinstance(rows, dict):
            continue
        out["windows"][name] = {
            op: {"calls": _integer(rows[op].get("calls")), "ok": _integer(rows[op].get("ok")),
                 "empty": _integer(rows[op].get("empty")), "errors": _integer(rows[op].get("errors")),
                 "mean_ms": _number(rows[op].get("mean_ms"))}
            for op in _USAGE_OPERATIONS if isinstance(rows.get(op), dict)}
    return out


def _public_record(data: dict) -> dict:
    """The selected record and its authorized revisions, through a nested allowlist."""
    record = _public_row(data)
    if record is None:
        raise HTTPException(503, "Palimpsest authority returned an unexpected shape")
    # ``history`` holds prior revision snapshots (not correction events). Only a
    # validated revision number and timestamp survive; snapshot content, source
    # and category are never forwarded, and an unreadable snapshot is counted,
    # not rendered as an empty object.
    history = data.get("history")
    snapshots = history[-_MAX_REVISIONS:] if isinstance(history, list) else []
    revisions, unreadable = [], 0
    for item in snapshots:
        revision = _integer(item.get("revision")) if isinstance(item, dict) else None
        stamp = _text(item.get("updated_at"), 64) if isinstance(item, dict) else None
        if revision is None or revision < 1 or stamp is None or _instant(stamp) is None:
            unreadable += 1
            continue
        revisions.append({"revision": revision, "updated_at": stamp})
    record["revisions"] = revisions
    if unreadable:
        record["revisions_unreadable"] = unreadable
    return record


def _settings_module():
    """The plugin's settings module, under either deployed file name."""
    for name in ("hermes_authority_store", "authority_store"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    raise ImportError("the Palimpsest settings module is missing beside the panel")


def _active_home() -> Path | None:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home()).resolve()
    except Exception:  # noqa: BLE001 - a host without the helper serves nothing
        return None


def _client(response: Response):
    """A read client for this dashboard's own profile, or a refusal."""
    response.headers["Cache-Control"] = "no-store"
    home = _active_home()
    module = _settings_module()
    if home is None:
        raise HTTPException(403, "Palimpsest needs a Hermes profile to resolve")
    try:
        settings = module.load_authority_settings(home)
    except Exception:  # noqa: BLE001 - an invalid configuration is a refusal, not a crash
        raise HTTPException(503, "Palimpsest authority configuration is invalid") from None
    if settings is None:
        raise HTTPException(503, "Palimpsest does not back this profile")
    if Path(settings.hermes_home).resolve() != home:
        raise HTTPException(403, "Palimpsest is restricted to this dashboard's profile")
    try:
        return module.build_authority_client(settings)
    except Exception:  # noqa: BLE001
        raise HTTPException(503, "Palimpsest authority credentials are unavailable") from None


def _read(tool: str, arguments: dict, response: Response):
    """Forward one read-only authority tool call; never echo a credential."""
    response.headers["Cache-Control"] = "no-store"
    client = _client(response)
    try:
        result = client.call(tool, arguments)
    except Exception:  # noqa: BLE001 - transport or refusal: the panel shows unavailable
        raise HTTPException(503, "Palimpsest authority is unavailable",
                            headers={"Cache-Control": "no-store"}) from None
    if not isinstance(result, dict):
        raise HTTPException(503, "Palimpsest authority returned an unexpected shape")
    return result


@router.get("/library")
def library(response: Response, offset: int = Query(0, ge=0, le=1000)):
    return _public_page(_read("memory_browse", {"limit": _LIBRARY_PAGE, "offset": offset}, response))


@router.post("/search")
def search(body: dict, response: Response):
    query = body.get("query") if isinstance(body, dict) else None
    if (not isinstance(body, dict) or set(body) != {"query"} or not isinstance(query, str)
            or not query.strip() or len(query) > _MAX_QUERY):
        raise HTTPException(422, f"Enter a query of up to {_MAX_QUERY} characters")
    return _public_search(_read("memory_search_hybrid", {"query": query.strip(), "limit": _SEARCH_LIMIT}, response))


@router.get("/health")
def health(response: Response):
    return _public_health(_read("memory_health", {}, response))


@router.post("/cognition/preview")
def cognition_preview(request: Request, body: dict, response: Response):
    """One authenticated dashboard interaction, never a chat or a durable binding."""
    response.headers["Cache-Control"] = "no-store"
    query = body.get("query")
    if set(body) != {"query"} or not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY:
        raise HTTPException(422, "Expected a bounded query")
    try:
        import json
        import secrets
        import time
        from hermes_cli.dashboard_auth.base import Session
        from hermes_cli.dashboard_auth.registry import get_provider
        try:
            from palimpsest.cognition import Authority
            from palimpsest.cognition_bridge import Bridge, enabled
        except ImportError:
            Authority = None
            enabled = _settings_module()._authority_client_module().cognition_access_enabled

        session = request.state.session
        home = _active_home()
        if (type(session) is not Session or not session.user_id or not session.provider
                or not session.access_token or home is None or not enabled()):
            raise PermissionError
        provider = get_provider(session.provider)
        module = _settings_module()

        def binding():
            if not enabled() or _active_home() != home or get_provider(session.provider) is not provider:
                raise PermissionError
            raw = module._open_regular(home / "cognition-owner.json", limit=4096, private=True)
            grant = json.loads(raw)
            settings = module.load_authority_settings(home)
            if settings.hermes_home != home or not settings.read_token_file:
                raise PermissionError
            expected = dict(provider=session.provider, org_id=session.org_id, user_id=session.user_id,
                            home=str(home), namespace=settings.namespace, workspace=settings.workspace,
                            endpoint=settings.endpoint)
            generation = grant.pop("generation")
            if grant != expected or not isinstance(generation, str) or not generation.strip():
                raise PermissionError
            path = settings.read_token_file
            if path.resolve(strict=True) != path or path.parent != home:
                raise PermissionError
            return raw, settings, module.read_token_file(path)

        def verified():
            if request.state.session is not session or session.expires_at <= time.time():
                return False
            fresh = provider.verify_session(access_token=session.access_token)
            return (type(fresh) is Session and fresh.expires_at > time.time()
                    and (fresh.provider, fresh.org_id, fresh.user_id, fresh.access_token)
                    == (session.provider, session.org_id, session.user_id, session.access_token))

        if not verified():
            raise PermissionError
        original = binding()
        _, settings, token = original
        if Authority is None:
            result = module.managed_private_read(settings, token, query, False,
                                                 lambda: verified() and binding() == original)
        else:
            source = Authority(settings.endpoint, settings.namespace, settings.workspace, token, exact_bridge=True)
            result = Bridge(None).call(source, secrets.token_urlsafe(24), "preview", {"query": query},
                                       lambda: binding() == original)
        if result.get("status") != "ok" or not verified() or binding() != original:
            raise PermissionError
        return {"refs": [{"id": row["id"], "revision": row["revision"]} for row in result["refs"]]}
    except Exception:  # Login, scope, optional runtime and evidence failures are indistinguishable.
        raise HTTPException(403, "Preview unavailable", headers={"Cache-Control": "no-store"}) from None


@router.get("/cognition/status")
def cognition_status(response: Response):
    """Preserve the existing host capability probe without widening authority access."""
    response.headers["Cache-Control"] = "no-store"
    try:
        status = _settings_module().native_cognition_status()
    except Exception:  # noqa: BLE001 - optional host API has a safe generic fallback
        return {"state": "unavailable"}
    if not isinstance(status, dict):
        return {"state": "unavailable"}
    state = _choice(status.get("state"), {"disabled", "needs_configuration", "unavailable", "available"})
    out = {"state": state if state != "unknown" else "unavailable"}
    if status.get("reason") == "host_admission_unavailable":
        out["reason"] = "host_admission_unavailable"
    return out


@router.get("/usage")
def usage(response: Response):
    return _public_usage(_read("memory_usage", {}, response))


@router.get("/inspect")
def inspect(response: Response, id: str = Query(..., max_length=64)):
    """One explicit, scoped read of the selected record; never called per list row."""
    if not _ID.fullmatch(id):
        raise HTTPException(422, "Enter a valid memory identifier")
    return _public_record(_read("memory_inspect", {"id": id}, response))


@router.get("/view", response_class=HTMLResponse)
def view(response: Response, offset: int = Query(0, ge=0, le=1000)):
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'; base-uri 'none'"
        ),
    }
    status = 200
    try:
        data = _read("memory_browse", {"limit": _LIBRARY_PAGE, "offset": offset}, response)
        cards = []
        for row in _public_rows(data["results"]):
            card = (
                f"<article><small>{escape(str(row.get('category', '')))} · revision "
                f"{int(row.get('revision', 0))}</small><p>{escape(row['content'])}</p></article>"
            )
            cards.append(card)
        body = "".join(cards) or "<p>No active memories on this page.</p>"
        if offset:
            body += f'<a href="?offset={max(0, offset - _LIBRARY_PAGE)}">Previous</a> '
        if type(data.get("next_offset")) is int:
            body += f'<a href="?offset={data["next_offset"]}">Next</a>'
    except (HTTPException, ValueError, KeyError, TypeError, IndexError) as error:
        status = error.status_code if isinstance(error, HTTPException) else 503
        body = '<p role="alert">Could not load Palimpsest memories.</p><a href="?offset=0">Retry</a>'
    page = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Palimpsest · Memory library</title><style>\n"
        ":root{color-scheme:dark light;font:16px/1.55 system-ui}"
        "body{max-width:54rem;margin:auto;padding:1rem}h1{margin:.3rem 0}"
        "article{border:1px solid GrayText;border-radius:.6rem;padding:.75rem;"
        "margin:0 0 .7rem;overflow-wrap:anywhere}article p{white-space:pre-wrap;"
        "margin:.4rem 0 0}small{color:GrayText}a{margin-right:.8rem}\n"
        "</style><main><h1>Palimpsest</h1><p>Memory library · read-only</p>"
        + body
        + "</main></html>"
    )
    return HTMLResponse(page, status_code=status, headers=headers)