"""Structured evidence checks on the bounded, already eligible Native pool."""

from __future__ import annotations

import re
from datetime import date

from .retrieval import query_support_tokens

_ISO = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
_NAMED = re.compile(r"\b(" + "|".join(_MONTHS) + r") (\d{1,2}),? (\d{4})\b", re.I)


def normalize_dates(query):
    def iso(match):
        month, day, year = match.groups()
        try:
            return date(
                int(year), _MONTHS.index(month.lower()) + 1, int(day)
            ).isoformat()
        except ValueError:
            return match[0]

    return _NAMED.sub(iso, query)


def structured_candidates(query, fused, active):
    """None delegates to semantic admission; [] is an unsupported lookup."""
    text = normalize_dates(query)
    dates = set(_ISO.findall(text))
    terms = set(query_support_tokens(text))
    identifiers = {
        word
        for word in terms
        if any(c.isdigit() for c in word) and any(c.isalpha() for c in word)
    }
    if not dates and not identifiers:
        return None
    if dates and (len(dates) != 1 or "temporal" not in active):
        return []
    if identifiers and not {"lexical", "entity"}.intersection(active):
        return []
    terms -= dates | {
        "happened",
        "occurred",
        "find",
        "lookup",
        "show",
        "describe",
        "at",
    }
    if dates:
        terms -= {"calendar", "event", "events", "subject", "date"}
    if (
        terms
        and not identifiers
        and not {"dense", "lexical", "entity"}.intersection(active)
    ):
        if not re.search(r"\b(?:who|when|which|what|where)\b", text, re.I):
            return None
    out = []
    for row in fused:
        if dates and row.get("temporal_evidence") not in dates:
            continue
        evidence = set(query_support_tokens(row["content"]))
        if evidence & {"meet", "met", "meeting"} or {"calendar", "subject"} <= evidence:
            evidence.update({"meet", "met", "meeting"})
        if terms <= evidence:
            out.append(row)
    return out
