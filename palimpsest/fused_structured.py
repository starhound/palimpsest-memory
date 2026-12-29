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


def _predicates(words, *, facts=False):
    # Never stem identifiers. Only expand implications from facts to requests,
    # e.g. assignment is evidence of ownership, not the converse.
    result = set(words)
    for word in words:
        if word.isalpha() and len(word) > 4:
            base = re.sub(r"(?:ing|ed)$", "", word)
            if base != word and len(base) > 2:
                result.add(base)
                if base[-1] == base[-2]:
                    result.add(base[:-1])
    if result & {"ship", "send", "sent", "dispatch"}:
        result.update({"ship", "send", "sent", "dispatch"})
    if facts:
        if result & {"assigned", "responsible", "managed"}:
            result.add("owner")
        if result & {
            "awaiting",
            "pending",
            "open",
            "resolved",
            "closed",
            "blocked",
            "completed",
        }:
            result.add("status")
        if result & {"confirmed", "resolved", "concluded", "completed", "decided"}:
            result.add("outcome")
        if result & {"repaired", "replaced", "replacing", "corrected", "fixed"}:
            result.add("fix")
    return result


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
        "tell",
        "please",
        "know",
        "look",
        "up",
        "do",
        "you",
        "me",
        "at",
        "get",
    }
    if dates:
        terms -= {
            "calendar",
            "event",
            "events",
            "subject",
            "date",
            "recorded",
            "logged",
        }
    if identifiers:
        terms -= {"still", "now"}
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
        if identifiers and not identifiers <= evidence:
            continue
        facts = _predicates(evidence - identifiers, facts=True)
        if all(_predicates({term}) & facts for term in terms - identifiers):
            out.append(row)
    return out
