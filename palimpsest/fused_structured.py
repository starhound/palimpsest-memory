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


def missing_serial_value(terms, content):
    """A serial-number field name is not evidence of its value."""
    if not {"serial", "number"} <= set(terms):
        return False
    return not re.search(
        r"\bserial\s+number\b\s*(?:(?:is|was)\b\s*)?[:#=]?\s*"
        r"(?=[\w-]*\d)[\w-]+\b",
        content,
        re.I,
    )


def structured_candidates(query, fused, active):
    """None delegates to semantic admission; [] is an unsupported lookup."""
    text = normalize_dates(query)
    dates = set(_ISO.findall(text))
    # Strip only a leading lookup frame. A field or qualifier after it is
    # still required, even if it repeats a word from the frame itself.
    subject = re.sub(
        r"^(?:(?:what does|pull up|show|retrieve|list|find) (?:me )?(?:the )?"
        r"(?:notes?|records?|entry|entries|details) (?:for|from|on) |"
        r"(?:what|which) (?:note|entry|record) was (?:saved|logged|recorded) on )",
        "",
        " ".join(text.split()),
        flags=re.I,
    )
    subject = re.sub(
        r"^(find|look up|retrieve|show|list) (?:the )?exact ", r"\1 ", subject, flags=re.I
    )
    # A supplied booking code is a constraint, not a request for a code.
    subject = re.sub(r"\bbooked under\b", "booked", subject, flags=re.I)
    subject = re.sub(r",\s*code\s+(?=[\w-]*\d[\w-]*[?.]?$)", " ", subject, flags=re.I)
    terms = set(query_support_tokens(subject))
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
            "its",
            "calendar",
            "event",
            "events",
            "subject",
            "date",
            "recorded",
            "logged",
        }
    # A record lookup projects the whole entry, not the literal word "entry".
    # Preserve the subject and any requested field; actor questions still need
    # evidence of the action rather than just a timestamp or matching key.
    if re.match(
        r"(?:what|which|find|show|retrieve|look|describe|please|list|give|tell)\b",
        text.strip(),
        re.I,
    ):
        terms -= {
            "retrieve",
            "list",
            "give",
            "record",
            "records",
            "entry",
            "entries",
            "identifier",
        }
        if identifiers:
            terms -= {"refer", "say"}
        if dates:
            terms -= {"entered", "dated"}
    if identifiers:
        terms -= {"still", "now"}
    if (
        terms
        and not identifiers
        and not {"dense", "lexical", "entity"}.intersection(active)
    ):
        if not re.search(r"\b(?:who|when|which|what|where)\b", text, re.I):
            return None
    # Explicit schedule questions concern the stated plan, not the timestamp
    # of the record describing it. Never substitute a prose date for event time.
    schedule = dates and terms.intersection({"planned", "scheduled"})
    if schedule:
        if "lexical" not in active:
            return []
        terms -= {"planned", "scheduled"}

    def supports(fragment):
        evidence = set(query_support_tokens(fragment))
        if not identifiers <= evidence or missing_serial_value(terms, fragment):
            return False
        if evidence & {"meet", "met", "meeting"} or {"calendar", "subject"} <= evidence:
            evidence.update({"meet", "met", "meeting"})
        if dates and "time" in terms and terms & {"opening", "closing"}:
            evidence.discard("time")
        if dates and "time" in terms and re.search(
            r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\b(?:1[0-2]|[1-9])\s*[ap]m\b", fragment, re.I
        ):
            evidence.add("time")
        facts = _predicates(evidence - identifiers, facts=True)
        return all(_predicates({term}) & facts for term in terms - identifiers)

    if schedule:
        day = next(iter(dates))
        # Require local evidence, except for an explicit field of a single ticket.
        return [
            row
            for row in fused
            if any(
                supports(fragment)
                for fragment in _schedule_clauses(row["content"], day)
            )
        ]
    return [
        row
        for row in fused
        if (not dates or row.get("temporal_evidence") in dates)
        and supports(row["content"])
    ]


def _schedule_clauses(content, day):
    # A labelled date field may qualify the immediately preceding ticket.
    # Do not inherit from free prose or a record with multiple potential subjects.
    normalized = normalize_dates(content)
    field = re.fullmatch(
        r"\s*(?:ticket|case|order|request)\s+[\w-]+\s+for\s+([^.!?;,\n]+)\.\s+"
        r"(?:the\s+)?(?:planned|scheduled)\s+(\w+)\s+date\s*(?:is|:)\s*"
        + re.escape(day)
        + r"\.?\s*",
        normalized,
        re.I,
    )
    if field and not re.search(
        r"\b(?:and|but|while|whereas|not|never|cancelled|canceled)\b", field[1], re.I
    ):
        yield normalized
    for clause in re.split(
        r"[.!?;,\n]|\b(?:and|but|while|whereas)\b", normalized, flags=re.I
    ):
        if re.search(
            r"\b(?:not|never|no|cancelled|canceled|tentative|if)\b|n['\u2019]t\b",
            clause,
            re.I,
        ):
            continue
        plan = re.search(r"\b(?:planned|scheduled)\b", clause, re.I)
        if plan and _ISO.findall(clause) == [day] and day in clause[plan.end() :]:
            yield clause
