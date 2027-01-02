"""Structured evidence checks on the bounded, already eligible Native pool."""

from __future__ import annotations

import re
from datetime import date

from .retrieval import query_support_tokens
from .temporal import STAMP, aware_timestamp

_ACTION_STAMP = re.compile(rf"\b{STAMP.pattern}\b")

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


_WINDOW = re.compile(
    r"\b(?P<op>before|after|as of|since|between)\s+(?P<start>\d{4}-\d{2}-\d{2})"
    r"(?:\s+and\s+(?P<end>\d{4}-\d{2}-\d{2}))?\b",
    re.I,
)


def _utc_action_day(match):
    return aware_timestamp(match[0], "event").date().isoformat()


def calendar_action_supported(content, verbs, day):
    """A timestamp is not enough when the assertion contradicts or qualifies it."""
    if verbs.isdisjoint(query_support_tokens(content)):
        return False
    text = normalize_dates(" ".join(content.split()))
    try:
        text = _ACTION_STAMP.sub(_utc_action_day, text)
    except ValueError:
        return False
    if re.search(
        r"\b\d{4}-\d{2}-\d{2}T|"
        r"\b(?:not|never|no|if|unless|yesterday|tomorrow|previously)\b|n['\u2019]t\b|\?"
        r"|\b(?:almost|nearly|probably|possibly|perhaps|maybe|apparently|seemingly|"
        r"supposedly|allegedly|reportedly|presumably|likely|uncertain|unconfirmed|"
        r"unverified|unclear|rumou?red|suspected|believed|assumed|speculated)\b"
        r"|\b(?:expected|supposed|scheduled|predicted|estimated|said|thought|seems?|appears?) "
        r"(?:to|that)\b"
        r"|\b(?:might|may|could|would|should|must)(?:['\u2019]ve| (?:\w+ ){0,3}have)\b"
        r"|\b(?:before|after|by|until|since|around|between)\s+\d{4}-\d{2}-\d{2}\b",
        text,
        re.I,
    ):
        return False
    # An unparseable named date cannot silently become a metadata-only match.
    return not _NAMED.search(text) and all(d == day for d in _ISO.findall(text))


def event_window(text):
    """Parse one calendar-day filter. Ambiguous ranges never become point lookups."""
    match = _WINDOW.search(text)
    if not match or re.search(r"\b(?:scheduled|planned)\b", text, re.I):
        return None
    op, start, end = match.groups()
    op = op.lower()
    if (op == "between") != bool(end) or _ISO.findall(text) != [
        d for d in (start, end) if d
    ]:
        return ()
    try:
        if date.fromisoformat(start) > date.fromisoformat(end or start):
            return ()
    except ValueError:
        return ()
    return op, start, end


def within_window(window, day):
    if not window or not _ISO.fullmatch(day):
        return False
    op, start, end = window
    if op == "between":
        return start <= day <= end
    return {
        "before": day < start,
        "after": day > start,
        "since": day >= start,
        "as of": day <= start,
    }[op]


def _predicates(words, *, facts=False):
    # Never stem identifiers. Only expand implications from facts to requests,
    # e.g. assignment is evidence of ownership, not the converse.
    result = set(words)
    for word in words:
        if word.isalpha() and len(word) > 4:
            base = re.sub(r"(?:ing|ed)$", "", word)
            if base != word and len(base) > 2:
                result.add(base)
                if word.endswith("ed"):
                    result.add(base + "e")
                if base[-1] == base[-2]:
                    result.add(base[:-1])
    if result & {"ship", "send", "sent", "dispatch"}:
        result.update({"ship", "send", "sent", "dispatch"})
    if facts:
        if result & {"relocated", "transferred"}:
            result.add("moved")
        if result & {
            "reopened",
            "closed",
            "replaced",
            "updated",
            "relocated",
            "revised",
        }:
            result.add("changed")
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
        if result & {
            "red",
            "blue",
            "green",
            "yellow",
            "black",
            "white",
            "purple",
            "orange",
            "grey",
            "gray",
        }:
            result.add("color")
    return result


_ATTRIBUTES = (
    ({"temperature"}, r"temperature|degrees?|celsius|fahrenheit"),
    ({"weight", "weighs", "weigh"}, r"weigh(?:s|ed|t)?|kg|grams?|pounds?"),
    (
        {"color", "colour"},
        r"colou?r|red|blue|green|yellow|black|white|purple|orange|grey|gray",
    ),
    ({"quantity"}, r"quantity|count|units?"),
    ({"material"}, r"material|made (?:of|from)"),
    ({"author"}, r"author(?:ed)?|written by"),
    ({"approver"}, r"approver|approved by"),
    ({"deadline"}, r"deadline|due|by"),
)


def missing_attribute(terms, content):
    """A denial or an unsigned draft cannot establish a requested record field."""
    if "signed" in terms and not re.search(r"\bsigned\b", content, re.I):
        return True
    for names, field in _ATTRIBUTES:
        if names.isdisjoint(terms):
            continue
        for clause in re.split(r"[;\n]|\.(?!\d)|\bbut\b", content, flags=re.I):
            if not re.search(rf"\b(?:{field})\b", clause, re.I):
                continue
            if not re.search(
                r"\b(?:no|not|never|without|unknown|missing|unspecified|unavailable|omitted|absent)\b|n['’]t\b|\?",
                clause,
                re.I,
            ):
                break
        else:
            return True
    return False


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


def _requires_cause(text):
    """Causal questions need an explicit causal relation, not event membership."""
    return bool(re.search(r"\b(?:why|cause|causes|caused|reason)\b", text, re.I))


def _has_causal_evidence(text):
    return bool(
        re.search(
            r"\b(?:because|due to|caused by|result(?:ed|s)? from|reason for)\b",
            text,
            re.I,
        )
    )


def _reference_value_request(text):
    """Parse only single-reference value lookups; preserve the entire field."""
    ref = r"reference (?P<ref>[\w-]*\d[\w-]*)"
    for frame in (
        rf"(?:(?:could|can) you )?(?:check|look up) (?:the )?(?:\w+ )?{ref} and tell me what value it (?:gives|lists|records)",
        rf"what value does {ref} (?:give|list|record)",
    ):
        match = re.fullmatch(
            frame + r" for (?:the )?([\w-]+(?: [\w-]+)*)[?.]?",
            " ".join(text.split()),
            re.I,
        )
        if match:
            return match["ref"], match[2]
    return None


def _supports_reference_value(content, reference, field):
    """Require a direct assertion, not incidental words or another field's value."""
    assertion = re.compile(
        rf"\breference {re.escape(reference)} (?:records|states|lists|says) (?:that )?(?:the )?"
        rf"{re.escape(field)} (?:is|are|was|were|equals) (.+)",
        re.I,
    )
    for clause in re.split(r"[;.!?\n]", content):
        match = assertion.search(" ".join(clause.split()))
        if (
            match
            and not re.search(
                r"\b(?:no|not|never|unknown|missing|unavailable|omitted|absent|unspecified|pending|redacted|unconfirmed|if|unless)\b|n['’]t\b",
                clause,
                re.I,
            )
            and re.search(r"\w", match[1])
        ):
            return True
    return False


def _maintenance_candidates(query, fused):
    """Distinguish keeping an object operational from possessing it."""
    request = re.fullmatch(
        r"(?:who|which person) (?:maintains (?:the )?([a-z]+(?: [a-z]+){0,4})|"
        r"(?:is responsible for keeping|keeps) (?:the )?([a-z]+(?: [a-z]+){0,4}) (?:working|running))\??",
        " ".join(query.casefold().split()),
    )
    if not request:
        return None
    obj = request[1] or request[2]
    if re.search(r"\b(?:at|by|in|for|of|and|or|from|that|which)\b", obj):
        return None
    if obj.endswith(" timepiece"):
        obj = obj.removesuffix("timepiece") + "(?:timepiece|clock)"
    noun = rf"(?:the )?(?:public )?{obj}"
    action = re.compile(
        # A word boundary also matches possessives and noun prefixes.
        rf"\b(?:maintains {noun}|keeps {noun} (?:running|working|operational))"
        r"(?=\s*(?:$|,)|\s+(?:at|in|on|for|since|during|every|daily|weekly|monthly|annually)\b)",
        re.I,
    )
    results = []
    for row in fused:
        if row.get("eligible") is False:
            continue
        for clause in re.split(r"[.!;\n]", row["content"]):
            if re.search(
                r"\b(?:no|not|never|without|if|unless|formerly|previously|might|may)\b|n['’]t\b|\?",
                clause,
                re.I,
            ):
                continue
            match = action.search(clause)
            if match and re.search(
                r"(?:^|,\s*)[A-Z][\w'-]+(?: [A-Z][\w'-]+){1,3}(?:, an? [\w -]+,)?$",
                clause[: match.start()].strip(),
            ):
                results.append(row)
                break
    return results


_EVENT_CHANGES = {
    "cancellation": ("cancelled", "canceled", "called off"),
    "postponement": ("postponed", "put off"),
}
_EVENT_FORMS = {verb: change for change, forms in _EVENT_CHANGES.items() for verb in forms}
# Bound both slots together: a crossing can be a water journey, but a rail
# crossing names a different thing from a rail journey.
_JOURNEY_ALIASES = (
    ({"rail", "train"}, {"trip", "journey"}),
    ({"coach", "bus"}, {"trip", "journey"}),
    ({"air", "plane", "airplane"}, {"trip", "journey"}),
    ({"boat", "ferry"}, {"trip", "journey", "crossing", "voyage"}),
    ({"bike", "bicycle"}, {"trip", "ride"}),
    ({"cab", "taxi"}, {"trip", "ride"}),
)


def _same_journey(requested, observed):
    # Restrict substitutions to common nouns; never discard a proper name,
    # project qualifier, number, route or time to force a match.
    if not (requested.islower() and observed.islower()):
        return False
    left, right = requested.split(), observed.split()
    if len(left) != 2 or len(right) != 2:
        return False
    return any(
        {left[0], right[0]} <= modes and {left[1], right[1]} <= heads
        for modes, heads in _JOURNEY_ALIASES
    )


def _event_cause_candidates(query, fused):
    """Bind the event, its change of status and its explanation to one claim."""
    noun = r"[a-z-]+(?: [a-z-]+){0,5}"
    request = re.fullmatch(
        rf"why (was|were) (?:the )?({noun}) ({'|'.join(_EVENT_FORMS)})\??",
        " ".join(query.split()), re.I,
    )
    if not request:
        return None
    subject = request[2]
    change = _EVENT_FORMS[request[3].casefold()]
    verbs = "|".join(_EVENT_CHANGES[change])
    passive = re.compile(
        rf"(?:the )?({noun}) {request[1]} (?:{verbs}) "
        r"(?:due to|because(?: of)?|owing to|on account of) (.+)", re.I,
    )
    active = re.compile(
        rf"({noun}) (?:caused|forced|prompted|led to) (?:the )?{change} of (?:the )?({noun})", re.I,
    )
    causative = re.compile(
        rf"({noun}) caused (?:the )?({noun}) to be (?:{verbs})", re.I,
    )
    uncertain = re.compile(
        r"\b(?:no|never|if|unless|or|unknown|undisclosed|unspecified|unconfirmed|tbd|"
        r"almost|nearly|unclear|uncertain|undetermined|unexplained|mystery|unverified|"
        r"perhaps|possibly|might|could|would|allegedly|reportedly|said|denied|claimed|"
        r"suggests?|suspected|believes?|thinks?|thought|says?|rumored)\b|n['\u2019]t\b|\?",
        re.I,
    )
    exact, alternatives = {}, {}
    for row in fused:
        if row.get("eligible") is False or "dense" not in row.get("candidate_sources", ()):
            continue
        for clause in re.split(r"[.!;\n]", row["content"]):
            clause = " ".join(clause.split())
            if not clause or len(clause) > 512 or uncertain.search(clause):
                continue
            if match := passive.fullmatch(clause):
                event, reason = match.groups()
            elif match := active.fullmatch(clause) or causative.fullmatch(clause):
                reason, event = match.groups()
            else:
                continue
            # A denial of the cause is different from a negative reason
            # (e.g. "the speaker decided not to attend").
            if re.search(rf"\b(?:not(?! to\b)|may|(?:was|were) (?:{verbs}))\b", reason, re.I):
                continue
            if not set(query_support_tokens(reason)) - {"of", "reason", "reasons", "cause", "causes"}:
                continue
            key = (event.casefold(), reason.casefold())
            if event.casefold() == subject.casefold():
                exact.setdefault(key, row)
            elif _same_journey(subject, event):
                alternatives.setdefault(key, row)
    # Prefer literal subjects; never rank competing explanations by similarity.
    supported = exact or alternatives
    return list(supported.values()) if len(supported) == 1 else []


def structured_candidates(query, fused, active):
    """None delegates to semantic admission; [] is an unsupported lookup."""
    text = normalize_dates(query)
    if "dense" in active:
        event = _event_cause_candidates(query, fused)
        if event is not None:
            return event
    maintenance = _maintenance_candidates(query, fused) if "dense" in active else None
    if maintenance is not None:
        return maintenance
    requires_cause = _requires_cause(text)
    reference_value = _reference_value_request(text)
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
        r"^(find|look up|retrieve|show|list) (?:the )?exact ",
        r"\1 ",
        subject,
        flags=re.I,
    )
    # A supplied booking code is a constraint, not a request for a code.
    subject = re.sub(r"\bbooked under\b", "booked", subject, flags=re.I)
    subject = re.sub(r",\s*code\s+(?=[\w-]*\d[\w-]*[?.]?$)", " ", subject, flags=re.I)
    terms = set(query_support_tokens(subject))
    count = re.search(r"\bhow many\s+([\w-]+)", text, re.I)
    if count:
        terms.discard("many")
    destination = bool(
        re.search(r"\bwhere\b", text, re.I)
        and terms & {"sent", "shipped", "dispatched"}
    )
    identifiers = {
        word
        for word in terms
        if any(c.isdigit() for c in word) and any(c.isalpha() for c in word)
    }
    if not dates and not identifiers:
        return None
    window = event_window(text) if dates else None
    nearest = False
    if window is not None:
        if not window or "temporal" not in active:
            return []
        terms -= set(query_support_tokens(_WINDOW.search(text)[0]))
        nearest = bool(
            re.search(
                r"\b(?:immediately|most recent|latest|earliest|first|last)\b",
                text,
                re.I,
            )
        )
        if nearest:
            terms -= {
                "immediately",
                "most",
                "recent",
                "latest",
                "earliest",
                "first",
                "last",
            }
    elif dates and (len(dates) != 1 or "temporal" not in active):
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
        # Project reference language, not the event predicate or its subject.
        if re.match(
            r"\s*(?:read|name|identify|find|list|show|what|which|on|for)\b", text, re.I
        ):
            terms -= {"identify", "read", "dated", "entry", "record", "note"}
            if re.search(
                r"\b(?:identify|describe|name|state) (?:the )?(?:action|work|task)\b",
                text,
                re.I,
            ):
                terms -= {"action", "work", "performed", "state", "from"}
            if re.search(
                r"\b(?:which|what|name) (?:the )?(?:item|object|component|instrument)\b",
                text,
                re.I,
            ):
                terms -= {"name", "item", "object", "component", "instrument"}
            if re.search(r"\baccording to\b", text, re.I):
                terms.discard("according")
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

    completed_task = bool(dates and re.search(r"\btask was completed\b", text, re.I))
    if completed_task:
        terms -= {"task", "completed"}

    def supports(fragment):
        if requires_cause or count or destination:
            # Keep the requested value with its event and literal anchor.
            return any(
                supports_clause(clause)
                for clause in re.split(r"[;!?\n]|\.(?!\d)", fragment)
                if not re.search(
                    r"\b(?:not|no|never|unknown|unless|if)\b|n['’]t\b", clause, re.I
                )
            )
        return supports_clause(fragment)

    def supports_clause(fragment):
        evidence = set(query_support_tokens(fragment))
        if reference_value:
            reference, field = reference_value
            return _supports_reference_value(fragment, reference, field)
        if requires_cause and not _has_causal_evidence(fragment):
            return False
        if count and not re.search(
            rf"(?<![\w.-])\d+(?:,\d{{3}})*\s+{re.escape(count[1])}\b", fragment, re.I
        ):
            return False
        if destination:
            if not re.search(
                r"\b(?:went|sent|shipped|dispatched)\s+to\s+(?!an? unknown\b)\w+",
                fragment,
                re.I,
            ):
                return False
            evidence.update({"sent", "shipped", "dispatched"})
        if re.search(
            r"\b(?:reached|arrived|departed|passed|completed)\b", text, re.I
        ) and re.search(r"\b(?:scheduled|planned|expected)\b", fragment, re.I):
            return False
        if completed_task and (
            not re.search(
                r"\b(?:completed|finished|reconciled|repaired|installed|inspected|certified|"
                r"calibrated|replaced|resolved|processed|delivered|verified|approved|fixed)\b",
                fragment,
                re.I,
            )
            or re.search(
                r"\b(?:not|never|pending|planned|scheduled|cancelled|if|unsigned|delayed|postponed)\b",
                fragment,
                re.I,
            )
        ):
            return False
        if (
            not identifiers <= evidence
            or missing_serial_value(terms, fragment)
            or missing_attribute(terms, fragment)
        ):
            return False
        if evidence & {"meet", "met", "meeting"} or {"calendar", "subject"} <= evidence:
            evidence.update({"meet", "met", "meeting"})
        if dates and "time" in terms and terms & {"opening", "closing"}:
            evidence.discard("time")
        if (
            dates
            and "time" in terms
            and re.search(
                r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b|\b(?:1[0-2]|[1-9])\s*[ap]m\b",
                fragment,
                re.I,
            )
        ):
            evidence.add("time")
        facts = _predicates(evidence - identifiers, facts=True)
        return all(_predicates({term}) & facts for term in terms - identifiers)

    if window:
        matched = [
            row
            for row in fused
            if within_window(window, row.get("temporal_evidence", ""))
            and supports(row["content"])
        ]
        reverse = window[0] in {"before", "as of"}
        if re.search(r"\b(?:earliest|first)\b", text, re.I):
            reverse = False
        elif re.search(r"\b(?:latest|last|most recent)\b", text, re.I):
            reverse = True
        matched.sort(key=lambda row: row["temporal_evidence"], reverse=reverse)
        if nearest and matched:
            return [
                r
                for r in matched
                if r["temporal_evidence"] == matched[0]["temporal_evidence"]
            ]
        return matched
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
        if row.get("eligible") is not False
        and (not dates or row.get("temporal_evidence") in dates)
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


# Only attempt a join when the requested relationship can be checked on
# both sides. Other questions continue through ordinary semantic admission.
_CHAIN_ROLES = (
    (
        r"which team (?:handles|should bring) (?:the )?equipment (?:required by|that) ",
        r"\b(?:requires?|needs?|specifies)\b",
        r"\b(?:crew|team|group)\b.*?\b(?:stores?|handles?|brings?|supplies)\b",
    ),
    (
        r"which (?:vendor|supplier) (?:can provide|supplies) (?:the )?(?:replacement )?(?:part|equipment) (?:specified for|that) ",
        r"\b(?:requires?|needs?|specifies|calls for)\b",
        r"\b(?:stocks?|supplies|provides?|sells?)\b",
    ),
    (
        r"who (?:should be contacted|manages) (?:to arrange |for )?access to (?:the )?room used for ",
        r"\b(?:installed|located|housed) in\b",
        r"\b(?:manages|controls|coordinates)\b(?=.+\baccess\b)",
    ),
)
_CHAIN_NEGATION = re.compile(
    r"\b(?:not|never|no|without|except|unless|if|cannot|may|might|previously|formerly)\b|n['’]t\b|\?",
    re.I,
)


def _bridge_object(text):
    # Preserve single-letter room labels, quantities and object modifiers.
    text = re.split(r"\b(?:and|for|access|or)\b", text, maxsplit=1, flags=re.I)[0]
    words = re.findall(r"[\w-]+", text.casefold())
    if words and words[0] in {"a", "an", "the"}:
        words.pop(0)
    if not 2 <= len(words) <= 8:
        return ()
    if len(words[-1]) > 4 and words[-1].endswith("s") and not words[-1].endswith("ss"):
        words[-1] = words[-1][:-1]
    return tuple(words)


def join_two_record_evidence(query, fused, *, max_candidates=16):
    """Join a scoped subject to a custodian or supplier through a shared object."""
    for pattern, source, destination in _CHAIN_ROLES:
        frame = re.match(pattern, query.strip(), re.I)
        if frame:
            break
    else:
        return []
    subject = re.sub(
        r"\s+(?:specifically )?needs?[?.]?$",
        "",
        frame.string[frame.end() :],
        flags=re.I,
    )
    anchors = set(query_support_tokens(subject))
    if len(anchors) < 2 or _CHAIN_NEGATION.search(subject.rstrip("?")):
        return []
    sources, targets = [], []
    for row in fused[:max_candidates]:
        if row.get("eligible") is False or not row.get("candidate_sources"):
            continue
        content = row["content"]
        if len(content) > 2048 or _CHAIN_NEGATION.search(content):
            continue
        for clause in re.split(r"[.!?;,\n]|\b(?:but|whereas)\b", content, flags=re.I)[
            :8
        ]:
            left = re.search(source, clause, re.I)
            if left and anchors <= set(query_support_tokens(clause[: left.start()])):
                if re.search(r"\b(?:and|or)\b", clause[left.end() :], re.I):
                    return []
                sources.append((row, _bridge_object(clause[left.end() :])))
            right = re.search(destination, clause, re.I)
            if right and clause[: right.start()].strip():
                tail = re.sub(
                    r"^\s*and checks? out\s+", "", clause[right.end() :], flags=re.I
                )
                targets.append((row, _bridge_object(tail)))
    matches = [
        (a, b)
        for a, x in sources
        for b, y in targets
        if a["id"] != b["id"] and x and x == y
    ]
    return list(matches[0]) if len(matches) == 1 else []
