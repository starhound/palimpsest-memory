"""Profile-scoped, read-only Hermes dashboard bridge for the Palimpsest authority.

The panel is a window onto the authority the active profile is already bound to:
it reads the same settings the provider uses (``authority.json`` or the catalog
environment configuration) and forwards a small, fixed set of read tools. It never
holds a credential of its own, never accepts an endpoint from the request, and
refuses to serve a profile that is not the one this dashboard runs for.
"""
from __future__ import annotations

import importlib
import sys
from html import escape
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import HTMLResponse

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

router = APIRouter()

_LIBRARY_PAGE = 20
_SEARCH_LIMIT = 15
_MAX_QUERY = 512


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
    return _read("memory_browse", {"limit": _LIBRARY_PAGE, "offset": offset}, response)


@router.post("/search")
def search(body: dict, response: Response):
    query = body.get("query") if isinstance(body, dict) else None
    if (not isinstance(body, dict) or set(body) != {"query"} or not isinstance(query, str)
            or not query.strip() or len(query) > _MAX_QUERY):
        raise HTTPException(422, f"Enter a query of up to {_MAX_QUERY} characters")
    return _read("memory_search_hybrid", {"query": query.strip(), "limit": _SEARCH_LIMIT}, response)


@router.get("/health")
def health(response: Response):
    return _read("memory_health", {}, response)


@router.get("/cognition/status")
def cognition_status(response: Response):
    """No authority contact or new permissions on dashboard discovery."""
    response.headers["Cache-Control"] = "no-store"
    if _active_home() is None:
        return {"state": "needs_configuration", "reason": "host_admission_unavailable"}
    return _settings_module().native_cognition_status()


@router.get("/usage")
def usage(response: Response):
    return _read("memory_usage", {}, response)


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
        for row in data["results"]:
            card = (
                f"<article><small>{escape(str(row['category']))} · revision "
                f"{int(row['revision'])}</small><p>{escape(row['content'])}</p></article>"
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
