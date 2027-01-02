"""Opt-in cognition over a deliberately small, pinned working set. No automatic capture."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
from time import monotonic

from . import capture_consent
from .authority_client import AuthorityClient, AuthorityClientError
from .cognition_output import public_result
from .retrieval import query_support_tokens, support_decision
from .security import AuthenticationError, CredentialRegistry
from .store import Store
from .temporal import instant_value

FUSED_DENSE_ABSTAIN_THRESHOLD = 0.45


def _pooled_embedding(encoding):
    valid = [
        index for index, (attended, special) in enumerate(
            zip(encoding.attention, encoding.special, strict=True)
        ) if attended and not special
    ]
    if not valid:
        return None
    vector = encoding.vectors[valid].mean(axis=0)
    norm = float((vector @ vector) ** 0.5)
    return vector / norm if norm else None


def _encode_by_length(encoder, texts, check_time):
    """Reduce batch padding without dropping or reassigning evidence."""
    if len(texts) <= 24:
        return encoder.encode(texts)
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    result = [None] * len(texts)
    for start in range(0, len(order), 24):
        check_time()
        positions = order[start:start + 24]
        encoded = encoder.encode([texts[i] for i in positions])
        for position, vector in zip(positions, encoded, strict=True):
            result[position] = vector
    return result


def _missing_fact(query, terms, evidence, content):
    """A topic mention alone cannot establish an explicitly requested fact."""
    from .fused_structured import missing_attribute, missing_serial_value

    if re.match(r"\s*(?:what|who) (?:is|are|was|were)\b", query, re.I):
        maintenance = {"updated", "reviewed", "verified", "edited", "redacted", "removed", "deleted"}
        if maintenance & evidence and not maintenance.intersection(terms):
            # A change notice with no new value is not the field itself.
            if not evidence.difference(terms, maintenance, {"details", "information", "record", "field", "recently"}):
                return True
    # A shared setting cannot establish either the requested object or action.
    action = re.match(
        r"\s*(?:which|what)\s+((?:[\w-]+\s+){1,3}?(?:(?:is|are|was|were)\s+\w+ed|\w+s))"
        r"\s+(?:on|in|at|aboard|under|inside|beside|near|during)\s+", query, re.I,
    )
    if action and evidence.isdisjoint(query_support_tokens(action[1])):
        return True
    if missing_serial_value(terms, content) or missing_attribute(terms, content):
        return True
    if "owner" in terms and evidence.isdisjoint({"owner", "ownership", "member", "responsible", "manages", "managed"}):
        return True
    if "code" in terms and not re.search(
        r"\bcode\b\s*(?:is\b|:|#)?\s*(?=[\w-]*\d)[\w-]{3,}\b", content, re.I,
    ):
        return True
    if set(terms) & {"cost", "price", "budget"} and not re.search(
        r"[$€£]\s*\d|\b\d+(?:[.,]\d+)?\s*(?:usd|dollars?|euros?|pounds?)\b|\bfree of charge\b", content, re.I,
    ):
        return True
    if re.match(r"\s*who\s+\w+ed\b", query, re.I) and not set(terms) & evidence & {
        term for term in terms if term.endswith("ed")
    } and "owner" not in terms:
        return True
    if "date" in terms and not re.search(
        r"\b(?:\d{4}|\d{1,2}/\d{1,2}|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
        r"january|february|march|april|may|june|july|august|september|october|november|december)\b",
        content, re.I,
    ):
        return True
    if re.match(r"\s*(?:why\b|what (?:caused|led to)\b)", query, re.I):
        if re.search(
            r"(?:\b(?:not|never|no)|n['’]t)\b[^.!?;]{0,48}\b"
            r"(?:because|due to|caus(?:e|ed|es|ing)|result(?:ed|ing)? from|owing to)\b",
            content,
            re.I,
        ):
            return True
        if set(terms) & {"fail", "failed", "failure"} and evidence.isdisjoint(
            {"fail", "failed", "failure", "broke", "stopped", "outage", "malfunctioned"}
        ):
            return True
        return not re.search(
            r"\b(?:because|due to|caus(?:e|ed|es|ing)|reason|led to|result(?:ed|ing) (?:in|from)|"
            r"triggered|prompted|forced|after|following|followed|rejected|owing to|prevented|so that)\b", content, re.I,
        )
    return False


def _question_parts(query):
    parts = re.split(r"\band\s+(?=(?:who|whom|whose|which|what|where|when|why|how)\b)",
                     query, maxsplit=4, flags=re.IGNORECASE)
    return parts if len(parts) <= 4 else [query]


_INCIDENT_TYPES = {"incident", "outage", "failure", "fire", "accident", "breach"}


def _canonical_causal_query(query, rows):
    """Resolve a generic incident only against unambiguous scoped evidence."""
    prepared = re.sub(
        r"^\s*what\s+(?:set\s+off|triggered|precipitated|brought\s+about)\b",
        "What caused", query, flags=re.I,
    )
    match = re.fullmatch(r"What caused (.+?) incident[?.]?", prepared, re.I)
    if not match or len(_question_parts(query)) != 1:
        return prepared
    subject = set(query_support_tokens(match[1]))
    if not subject:
        return prepared
    events = set()
    for row in rows:
        for sentence in re.split(r"[.!?;]", row["content"]):
            words = set(query_support_tokens(sentence))
            if subject <= words:
                events.update(words & _INCIDENT_TYPES)
    if len(events) == 1:
        return f"What caused {match[1]} {next(iter(events))}?"
    return prepared


def _dense_witnesses(query, rows, encoder, vectors):
    """Admit rows using the strongest bounded question-clause witness."""
    parts = _question_parts(query)
    if len(parts) == 1:
        yield from (row for row in rows if row.get("dense_similarity", -1) >= FUSED_DENSE_ABSTAIN_THRESHOLD)
        return
    clauses = [(part, set(query_support_tokens(part)), _pooled_embedding(enc))
               for part, enc in zip(parts, encoder.encode(parts), strict=True)]
    for row in rows:
        if row["id"] not in vectors:
            continue
        evidence = set(query_support_tokens(row["content"]))
        best = -1.0
        for part, terms, vector in clauses:
            if vector is None or not terms or not _compatible(part, terms, evidence, row["content"]):
                continue
            score = float(vector @ vectors[row["id"]])
            if terms & evidence:
                best = max(best, score)
            # An anaphoric follow-up can inherit the topic from the full question.
            if re.search(r"\b(?:it|issue|problem|that|this|fix|fixed|corrected|repair)\b", part, re.I) and re.search(
                r"\b(?:repaired|replaced|restored|resumed|corrected|resolved|succeeded|fixed|renewed|rotated)\b",
                row["content"], re.I,
            ):
                best = max(best, row.get("dense_similarity", -1))
        if best >= FUSED_DENSE_ABSTAIN_THRESHOLD:
            yield {**row, "clause_similarity": best}


_TIME_VALUE = re.compile(
    r"\b(?:\d{4}|\d{1,2}:\d{2}|\d{1,2}\s*[ap]m|noon|midnight|dawn|dusk|"
    r"today|tomorrow|yesterday|spring|summer|autumn|winter|morning|evening|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?|january|february|march|april|may|june|"
    r"july|august|september|october|november|december|"
    r"(?:at|by|until|around|from) (?:\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve))\b", re.I,
)
_PLACE_VALUE = re.compile(
    r"\b(?:at|in|on|inside|near|beside|behind|under|within|outside|to)\s+"
    r"(?:(?:a|an|the)\s+)?([\w-]+)", re.I,
)


def _dated_action(query, content):
    """Check an explicit date, completed action and its object in a single assertion."""
    text = " ".join(query.casefold().split()).rstrip("?.!")
    request = re.fullmatch(r"(?:give|tell me|what is) the date when (?:the )?(.+?) (?:was|were) (first )?(\w+ed)", text)
    arrival = re.fullmatch(r"when did (?:the )?(.+?) arrive", text)
    check = re.fullmatch(r"when (?:was|were) (?:the )?(.+?) checked", text)
    match = request or arrival or check
    if not match:
        return None
    words = match[1].split()
    if not 1 <= len(words) <= 7 or not all(w.isalpha() for w in words):
        return None
    for clause in re.split(r"[.!?;\n]|\b(?:but|whereas|and)\b", content.casefold()):
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", clause)
        if len(dates) != 1 or re.search(r"\b(?:no|not|never|unknown|if|unless|planned|scheduled|expected|cancelled|before|after|by|until)\b|n['’]t\b", clause):
            continue
        try:
            datetime.fromisoformat(dates[0])
        except ValueError:
            continue
        clause = " ".join(clause.split())
        if request:
            ordinal = request[2] or ""
            pattern = rf"\b{ordinal}{request[3]} (?:the )?{request[1]}\b"
            if re.search(pattern, clause) or re.search(rf"\b{request[1]} (?:was|were) {request[2] or ''}{request[3]}\b", clause):
                return True
        elif len(words) > 1:
            verb = "delivered" if arrival else "(?:tested|inspected)"
            prep = "to" if arrival else "(?:at|in|on)"
            for i in range(1, len(words)):
                place, obj = " ".join(words[:i]), " ".join(words[i:])
                if re.search(rf"\b{verb} (?:the )?(?:new )?{obj} {prep} (?:the )?{place}(?:[ ,]*$|,)", clause):
                    return True
    # Other date phrasings continue through normal predicate checks.
    return False if request and re.search(r"\b\d{4}-\d{2}-\d{2}\b", content) else None


def _storage_location(query, content):
    """Bind the holder before the verb, then the stored object and its location."""
    request = re.fullmatch(
        r"where (does|did) (.+?) (?:keep|store) (?:(?:the|its|their) )?([\w-]+(?: [\w-]+){0,5})",
        " ".join(query.casefold().split()).rstrip("?.!"),
    )
    if not request:
        return None
    holder = request[2].removeprefix("the ").split()
    if not 1 <= len(holder) <= 8:
        return None
    # These are equivalent as seed packaging, not as arbitrary containers.
    obj = re.escape(request[3])
    if request[3] in {"seed packets", "seed envelopes"}:
        obj = r"seed (?:packets|envelopes)"
    verbs = r"(?:keeps?|stores?)" if request[1] == "does" else r"(?:kept|stored)"
    action = re.compile(rf"\b{verbs} (?:the |its |their )?{obj} ")
    if "?" in content:
        return False
    for part in re.split(r"[.!?;\n]|\b(?:but|whereas|and|while)\b", content.casefold()):
        part = " ".join(part.split())
        if re.search(r"\b(?:no|not|never|unknown|if|unless|might|may|could|would|formerly|previously)\b|n['’]t\b", part):
            continue
        match = action.search(part)
        if not match:
            continue
        before = part[:match.start()].removeprefix("the ").split()
        # Match the whole holder: a longer name can designate a different site.
        if before != holder and not any(
            before == [*holder[i:], prep, *holder[:i]]
            for i in range(1, len(holder)) for prep in ("at", "in", "on")
        ):
            continue
        place = _PLACE_VALUE.match(part, match.end())
        if place:
            location = part[place.start(1):].removeprefix("its ").removeprefix("their ")
            if not _TIME_VALUE.match(location) and not re.match(
                r"(?:its|their|a|an|the|location|unknown|undisclosed|transit|storage|good condition)\b", location
            ):
                return True
    return False


def _requested_slot_supported(query, content):
    """Require an answer in the same clause for simple predicate questions."""
    stored = _storage_location(query, content)
    if stored is not None:
        return stored
    normalized = " ".join(query.casefold().split()).rstrip("?.!")
    count = re.fullmatch(r"how many ([\w-]+) does (.+?) have", normalized)
    match = re.fullmatch(r"(when|where) (does|did|is|was) (.+)", normalized)
    if not count and not match:
        return None
    clauses = [part for part in re.split(r"[.!?;]|\b(?:but|whereas)\b", content, flags=re.I)
               if not re.search(r"\b(?:not|no|never|unknown|if|unless)\b|n['’]t\b", part, re.I)]
    if count:
        subject = set(query_support_tokens(count[2]))
        return any(subject <= set(query_support_tokens(part))
                   and re.search(rf"(?<![\w.-])\d+\s+{re.escape(count[1])}\b", part, re.I)
                   for part in clauses)
    kind, auxiliary, body = match.groups()
    words = body.split()
    if len(words) < 2 or set(words) & {"that", "which", "where", "of", "at", "by", "after", "before"}:
        return None
    # Copular location questions can end in a name rather than a verb.
    if auxiliary in {"is", "was"} and not words[-1].endswith("ed") and words[-1] not in {"open", "due"}:
        return None
    predicate = words[-1]
    for verb in ("store", "make", "keep", "put", "produce", "sell", "grow"):
        if verb in words[1:]:
            predicate = verb
            break
    subject = set(query_support_tokens(body)) - set(query_support_tokens(predicate))
    if not subject or not predicate.isalpha():
        return None
    stem = predicate.removesuffix("e")
    forms = {predicate, predicate + "s", stem + "ed", stem + "ing"}
    for part in clauses:
        if not subject <= set(query_support_tokens(part)):
            continue
        if not forms.intersection(re.findall(r"[\w-]+", part.casefold())):
            continue
        if kind == "when" and _TIME_VALUE.search(part):
            return True
        if kind == "where" and any(not _TIME_VALUE.fullmatch(m[1]) for m in _PLACE_VALUE.finditer(part)):
            return True
    return False


def _compatible(clause, terms, evidence, content):
    from .fused_relations import missing_endpoint

    if missing_endpoint(clause, content):
        return False
    slot_supported = _dated_action(clause, content)
    if slot_supported is None:
        slot_supported = _requested_slot_supported(clause, content)
    if slot_supported is False:
        return False
    history = {"old", "former", "previous", "prior", "historical", "formerly", "previously"}
    if terms & history and not evidence & history:
        return False
    if re.match(r"\s*what caused\b", clause, re.I) and not (terms & _INCIDENT_TYPES) <= evidence:
        return False
    literals = {term for term in terms if any(char.isdigit() for char in term)}
    names = set(re.findall(r"(?<!^)\b[A-Z][a-zA-Z0-9_-]+\b", clause.strip()))
    named = {name.casefold() for name in names} & terms
    if not (literals | named) <= evidence:
        return False
    return not _missing_fact(clause, terms, evidence, content)


def _rank_location_evidence(query, rows):
    """Prefer a new location over a repetition of the one in the question."""
    if len(rows) < 2 or not re.match(r"\s*where\b", query, re.I):
        return rows
    known = set(query_support_tokens(query))

    def has_location(row):
        content = row["content"]
        if re.search(r"\b(?:never|not|no|unknown)\b|n['’]t\b", content, re.I):
            return False
        for match in re.finditer(
            r"\b(?:at|in|on|inside|beside|behind|under|near|above|below|next to)\s+"
            r"(?:(?:a|an|the)\s+)?([\w-]+)", content, re.I,
        ):
            if set(query_support_tokens(match[1])) - known:
                return True
        return False

    # Stable partition only; never admit a rejected row or change other lanes.
    return sorted(rows, key=has_location, reverse=True)


def _measured_quantity(query, content):
    """Bind an explicit amount to its requested metric, subject and phase."""
    match = re.fullmatch(r"how much ([\w -]+?) did (.+?) have (after|before) (.+?)[?.]?", query, re.I)
    if not match:
        return None
    metric, subject, phase, event = match.groups()
    anchors = set(query_support_tokens(subject))
    context = set(query_support_tokens(event))
    if not anchors or not context:
        return False
    value = r"\d+(?:\.\d+)?\s+[a-z]+\b"
    label = re.escape(metric)
    amount = rf"\b(?:(?:retained|had|has|held)\s+{value}\s+of\s+{label}\b|{label}\s+(?:was|is|of)\s+{value})"
    phase = phase.casefold()
    required = anchors | context | {phase}
    opposite = "before" if phase == "after" else "after"
    for clause in re.split(r"[;!?]|\.(?!\d)", content):
        words = set(query_support_tokens(clause))
        if "test" in words:
            words.add("trial")
        if "following" in words:
            words.add("after")
        if not required <= words or words & {"never", "unknown", "unverified", opposite}:
            continue
        if re.search(r"\b(?:not|no)\b|n['’]t\b", clause, re.I):
            continue
        if re.search(amount, clause, re.I):
            return True
    return False


_STATE_CHANGES = {
    "break": "broke", "crack": "cracked", "freeze": "froze", "melt": "melted",
    "overheat": "overheated", "shatter": "shattered", "sink": "sank",
    "spoil": "spoiled", "go bad": "spoiled", "thaw": "thawed",
}
_NOUN_PHRASE = r"[\w-]+(?: [\w-]+){0,5}"
_UNCERTAIN_CAUSE = re.compile(
    r"\b(?:not|never|no|unknown|unconfirmed|uncertain|if|unless|may|might|could|would|"
    r"allegedly|reportedly|claimed|claims|denied|said|thought|suspected|possibly|"
    r"whether|doubts?|doubted|says?|suggested|speculated|believed|rumored|perhaps|"
    r"nearly|almost|or|previously|formerly|without)\b|n['\u2019]t\b|\?", re.I,
)


def _state_change_rejections(query, candidates, encoder, check_time):
    """Require an affirmative cause, effect and patient in a single assertion."""
    match = re.fullmatch(
        rf"what caused (?:the )?({_NOUN_PHRASE}) to (\w+(?: \w+)?)[?.]?", " ".join(query.split()), re.I
    )
    if not match or not (effect := _STATE_CHANGES.get(match[2].casefold())):
        return None
    requested = match[1]
    # Match only within a clause; never join a cause or effect from elsewhere.
    subject = r"(?:the |a |an )?[\w-]+(?: [\w-]+){0,2}"
    active = re.compile(rf"{subject} {effect} (?:the |a |an )?({_NOUN_PHRASE})", re.I)
    causal = re.compile(
        rf"(?:the |a |an )?({_NOUN_PHRASE}) {effect} (?:because(?: of)?|due to|owing to) {_NOUN_PHRASE}", re.I
    )
    explicit = re.compile(
        rf"{subject} caused (?:the |a |an )?({_NOUN_PHRASE}) to {re.escape(match[2])}", re.I
    )
    supported, comparisons = set(), {}
    for row in candidates:
        clauses = re.split(
            r"(?<=[.!?;])\s+|\b(?:but|whereas)\b|\band\s+(?=it\b)",
            " ".join(row["content"].split()),
        )
        for clause in clauses:
            clause = clause.strip()
            if clause.endswith((".", "!", ";")):
                clause = clause[:-1].rstrip()
            if not clause or _UNCERTAIN_CAUSE.search(clause):
                continue
            hit = causal.fullmatch(clause) or explicit.fullmatch(clause) or active.fullmatch(clause)
            if not hit:
                continue
            observed = hit[1]
            if requested.casefold() == observed.casefold():
                supported.add(row["id"])
                break
            if (len(requested.split()) == len(observed.split()) == 2
                    # A changed modifier on the same head can distinguish two
                    # objects even when the model treats them as nearly identical.
                    and requested.split()[1] != observed.split()[1]
                    and all(word.isalpha() and word.islower() for word in (requested + " " + observed).split())):
                comparisons[row["id"]] = observed
    if comparisons and not supported:
        # A similar sentence is not enough. Require both modifier and head
        # to align separately. Never substitute names or identifiers.
        phrases = [requested, *comparisons.values()]
        texts = list(dict.fromkeys(s for phrase in phrases for s in (phrase, *phrase.split())))
        check_time()
        encoded = encoder.encode(texts)
        check_time()
        vectors = dict(zip(texts, map(_pooled_embedding, encoded), strict=True))
        if any(v is None for v in vectors.values()):
            raise _Unavailable
        for ident, phrase in comparisons.items():
            pairs = zip((requested, *requested.split()), (phrase, *phrase.split()), strict=True)
            if all(float(vectors[left] @ vectors[right]) >= 0.60 for left, right in pairs):
                supported.add(ident)
        if len({comparisons[i] for i in supported}) > 1:
            supported.clear()  # competing paraphrases cannot identify a unique object
    return {row["id"] for row in candidates} - supported


def _topic_only_hits(query, candidates, encoder, vectors, check_time):
    """Compound witnesses have already passed clause-local checks."""
    if len(_question_parts(query)) > 1:
        return set()
    state_change = _state_change_rejections(query, candidates, encoder, check_time)
    if state_change is not None:
        return state_change
    terms = tuple(dict.fromkeys(query_support_tokens(query)))
    rejected = set()
    topics = {}
    for row in candidates:
        evidence = set(query_support_tokens(row["content"]))
        if not _compatible(query, set(terms), evidence, row["content"]):
            rejected.add(row["id"])
            continue
        # An explicit predicate, object and location in the same clause is
        # stronger than a small similarity advantage for the subject alone.
        if (_dated_action(query, row["content"]) is True
                or _storage_location(query, row["content"]) is True):
            continue
        measured = _measured_quantity(query, row["content"])
        if measured is not None:
            if not measured:
                rejected.add(row["id"])
            continue
        # Reporting verbs add no requested attribute to a record lookup.
        if "record" in terms and set(terms) - evidence <= {"specify", "state", "list", "give"}:
            continue
        common = [term for term in terms if term in evidence]
        if common and len(common) < len(terms):
            topics.setdefault(" ".join(common), []).append(row)
    if topics:
        for rows, enc in zip(topics.values(), encoder.encode(list(topics)), strict=True):
            topic = _pooled_embedding(enc)
            if topic is None:
                raise _Unavailable
            for row in rows:
                if float(topic @ vectors[row["id"]]) >= row["dense_similarity"]:
                    rejected.add(row["id"])
    return rejected


class _Unavailable(Exception):
    pass


class _RankingChanged(_Unavailable):
    """The current revision differs from the one used to rank a search hit."""


class _Invalidated(_Unavailable):
    """An authenticated snapshot disproved an exact binding, not an outage."""

    def __init__(self, scope, records):
        super().__init__()
        self.scope, self.records = scope, records


def _digest(*parts):
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _ref(row):
    return {"id": row["id"], "revision": row["revision"]}


_SELECTION_VERSION = "cognition-selection-v2"
_LEGACY_SELECTION_VERSION = "cognition-selection-v1"
SELECTION_MAX_IDS = 32
HOOK_DEADLINE_MS = 500
HOOK_ENVELOPE_BYTES = 2048
_SELECTION_KEYS = frozenset(("version", "query", "budget", "scope", "filters", "refs", "truncation", "digest"))
_SELECTION_FILTER_STAGES = ("state", "temporal", "category", "preference", "source", "prefetch")


def _finite_float(value):
    if isinstance(value, bool):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return round(result, 12) if math.isfinite(result) else 0.0


def _validate_budget(budget, *, hook=False):
    if not isinstance(budget, dict) or any(
        key not in {"max_ids", "max_bytes", "max_chars"} for key in budget
    ):
        raise ValueError("budget must contain max_ids, max_bytes or max_chars only")
    max_ids = budget.get("max_ids", SELECTION_MAX_IDS)
    if type(max_ids) is not int or not 1 <= max_ids <= SELECTION_MAX_IDS:
        raise ValueError("max_ids must be an integer between 1 and 32")
    limits = {}
    for name in ("max_bytes", "max_chars"):
        value = budget.get(name)
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(f"{name} must be a positive integer")
        limits[name] = value
    if limits["max_bytes"] is None and limits["max_chars"] is None:
        raise ValueError("an explicit max_bytes or max_chars budget is required")
    if hook:
        limits["max_bytes"] = min(
            limits["max_bytes"] if limits["max_bytes"] is not None else HOOK_ENVELOPE_BYTES,
            HOOK_ENVELOPE_BYTES,
        )
        limits["max_chars"] = min(
            limits["max_chars"] if limits["max_chars"] is not None else HOOK_ENVELOPE_BYTES,
            HOOK_ENVELOPE_BYTES,
        )
    normalized = {
        "max_ids": max_ids,
        "max_bytes": limits["max_bytes"],
        "max_chars": limits["max_chars"],
    }
    return max_ids, limits["max_bytes"], limits["max_chars"], normalized


def _scope_info(source, scope):
    if isinstance(source, Native):
        namespace, workspace = source._store.namespace, source._store.workspace
        backend = "native"
    elif isinstance(source, Authority):
        namespace, workspace = source._client.namespace, source._client.workspace
        backend = "authority"
    else:
        raise TypeError("trusted source adapter required")
    return {
        "backend": backend,
        "namespace": namespace,
        "workspace": workspace,
        "digest": _digest(scope),
    }


def _native_filters(store, consent_present):
    return {
        "scope": "candidate_scope_sql(principal)",
        "policy_stages": list(_SELECTION_FILTER_STAGES),
        "state": "active",
        "temporal": "eligible_at_read_time",
        "stale_status": ["current", "revalidated"],
        "conflict_status": [None, "resolved_winner"],
        "support_threshold_version": store.threshold_version,
        "freshness_policy_version": store.freshness_policy.version,
        "capture_consent": "checked" if consent_present else "absent",
        "prefetch": False,
        "semantic": False,
        "order": ["lexical_match_score:desc", "support_score:desc", "id:asc"],
        "automatic_recall": False,
        "selection_scope": "caller_readable_only",
    }


def _authority_filters():
    return {
        "scope": "authority_health_scope",
        "search": "memory_search_hybrid",
        "revision_check": "memory_inspect+memory_select_retained_revision",
        "state": "active",
        "temporal": "eligible_at_read_time",
        "conflict_status": [None, "resolved_winner"],
        "category": ["general", "user_pref", "fact", "procedure", "preference"],
        "source_not": ["canary"],
        "prefetch": False,
        "semantic": False,
        "order": ["lexical_match_score:desc", "support_score:desc", "id:asc"],
        "automatic_recall": False,
        "selection_scope": "caller_readable_only",
    }


def _selection_core(result):
    return {key: result[key] for key in ("version", "query", "budget", "scope", "filters", "refs", "truncation")}


def _select_candidates(query, budget, scope_info, filters, candidates, *, hook=False,
                       candidate_saturated=False):
    max_ids, max_bytes, max_chars, normalized = _validate_budget(budget, hook=hook)
    # Rank only on visible candidate fields plus the stable id tie-break; raw
    # FTS/BM25 statistics include rows outside the caller's scope.
    ordered = sorted(
        candidates,
        key=lambda candidate: (
            -_finite_float(candidate.get("lexical_match_score")),
            -_finite_float(candidate.get("support_score")),
            candidate["id"],
        ),
    )
    refs = []
    used_bytes = used_chars = 0
    for index, candidate in enumerate(ordered):
        if len(refs) >= max_ids:
            break
        content = candidate["content"]
        content_bytes = len(content.encode("utf-8"))
        content_chars = len(content)
        if max_bytes is not None and used_bytes + content_bytes > max_bytes:
            continue
        if max_chars is not None and used_chars + content_chars > max_chars:
            continue
        refs.append(
            {
                "id": candidate["id"],
                "revision": candidate["revision"],
                "reason": {
                    "code": "lexical_match_policy_eligible",
                    "rank": len(refs) + 1,
                    "search_rank": index + 1,
                    "lexical_match_score": _finite_float(candidate.get("lexical_match_score")),
                    "support_score": _finite_float(candidate.get("support_score")),
                    "content_bytes": content_bytes,
                    "content_chars": content_chars,
                },
            }
        )
        used_bytes += content_bytes
        used_chars += content_chars
    omitted_by_budget = len(refs) < len(ordered)
    result = {
        "version": _SELECTION_VERSION,
        "query": query,
        "budget": normalized,
        "scope": scope_info,
        "filters": filters,
        "refs": refs,
        "truncation": "confirmed" if omitted_by_budget else "unknown" if candidate_saturated else "none",
    }
    result["digest"] = _digest(_selection_core(result))
    if hook:
        while True:
            encoded = json.dumps(
                result, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            if len(encoded) <= HOOK_ENVELOPE_BYTES:
                return result
            if not result["refs"]:
                return {"status": "unavailable"}
            result["refs"] = result["refs"][:-1]
            result["truncation"] = "confirmed"
            result["digest"] = _digest(_selection_core(result))
    return result


def _validate_bind_ids(ids):
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 32
        or not all(isinstance(i, str) and 0 < len(i) <= 256 for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("provide 1–32 distinct source IDs")
    return ids


def _verify_selection(selection, source, scope, records, ids):
    if isinstance(selection, dict) and selection.get("version") == _LEGACY_SELECTION_VERSION:
        raise ValueError("selection v1 is no longer accepted; explicitly reselect")
    if not isinstance(selection, dict) or set(selection) != _SELECTION_KEYS:
        raise ValueError("invalid selection")
    if (
        selection["version"] != _SELECTION_VERSION
        or not isinstance(selection["query"], str)
        or not isinstance(selection["budget"], dict)
        or not isinstance(selection["filters"], dict)
        or not isinstance(selection["scope"], dict)
        or not isinstance(selection["refs"], list)
        or not isinstance(selection["digest"], str)
        or selection["truncation"] not in {"none", "confirmed", "unknown"}
        or len(selection["refs"]) > SELECTION_MAX_IDS
    ):
        raise ValueError("invalid selection")
    if selection["scope"] != _scope_info(source, scope):
        raise PermissionError("different selection scope")
    if selection["digest"] != _digest(_selection_core(selection)):
        raise ValueError("invalid selection digest")
    by_id = {}
    for item in selection["refs"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "revision", "reason"}
            or not isinstance(item["id"], str)
            or not isinstance(item["revision"], str)
            or not isinstance(item["reason"], dict)
            or item["id"] in by_id
        ):
            raise ValueError("invalid selection item")
        by_id[item["id"]] = item
    revisions = {row["id"]: row["revision"] for row in records}
    for ident in ids:
        item = by_id.get(ident)
        if item is None:
            raise ValueError("requested id not selected")
        if item["revision"] != revisions[ident]:
            raise _Unavailable


def validate_bind_selection(source, ids, selection):
    """Validate an exact selection against a fresh authorized snapshot without a sidecar."""
    if type(source) not in (Native, Authority):
        raise TypeError("trusted source adapter required")
    _validate_bind_ids(ids)
    scope, records = source.snapshot(ids)
    _verify_selection(selection, source, scope, records, ids)
    return scope, records


def revalidate_selection(source, selection):
    """Classify a selected set with no refs, counts, digest or comparison leaked.

    Shared bridge contract: ``ok`` only when every selected record is still
    authorized and exact; ``selection_changed`` only when every record remains
    readable but at least one revision differs; otherwise ``selection_unavailable``.
    An explicit new select is required in both non-ok outcomes.
    """
    if type(source) not in (Native, Authority):
        raise TypeError("trusted source adapter required")
    try:
        if (
            not isinstance(selection, dict)
            or set(selection) != _SELECTION_KEYS
            or selection.get("version") != _SELECTION_VERSION
            or selection.get("digest") != _digest(_selection_core(selection))
            or not isinstance(selection.get("refs"), list)
            or not 1 <= len(selection["refs"]) <= SELECTION_MAX_IDS
        ):
            return {"status": "selection_unavailable"}
        refs = selection["refs"]
        ids = []
        revisions = {}
        for item in refs:
            if (
                not isinstance(item, dict)
                or set(item) != {"id", "revision", "reason"}
                or not isinstance(item["id"], str)
                or not isinstance(item["revision"], str)
                or not isinstance(item["reason"], dict)
                or item["id"] in revisions
            ):
                return {"status": "selection_unavailable"}
            ids.append(item["id"])
            revisions[item["id"]] = item["revision"]
        scope, records = source.snapshot(ids, partial=True)
        if selection["scope"] != _scope_info(source, scope):
            return {"status": "selection_unavailable"}
        live = {row["id"]: row["revision"] for row in records}
        if len(live) != len(ids):
            return {"status": "selection_unavailable"}
        if any(live[ident] != revisions[ident] for ident in ids):
            return {"status": "selection_changed"}
        return {"status": "ok"}
    except (AuthenticationError, PermissionError, AuthorityClientError, _Unavailable,
            TypeError, ValueError, KeyError):
        return {"status": "selection_unavailable"}


class Native:
    """Reauthenticate on each fresh read-only Store snapshot, never a caller's pinned transaction."""

    def __init__(self, store: Store, token: str):
        self._store = Store(
            Path(store._path).resolve(),
            store.namespace,
            store.workspace,
            read_only=True,
            initialize=False,
            service_mode_path=store._service_mode_path,
        )
        self._token = token
        self._fused_dense_encoder = None
        self._fused_dense_encoder_key = None
        self._store.freshness_policy = store.freshness_policy
        self._store.support_threshold = store.support_threshold
        self._store.threshold_version = store.threshold_version

    def _snapshot_rows(self, db, store, actor, ids, *, partial=False, times=None):
        consent = None
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='capture_consent_events'"
        ).fetchone():
            consent = capture_consent.inspect(
                store, db, capture_consent.owner_key(store, actor)
            )
        identity = db.execute(
            "SELECT value FROM schema_meta WHERE key='database_id'"
        ).fetchone()
        if not identity or not identity[0]:
            raise _Unavailable
        scope = (
            store.namespace,
            store.workspace,
            _digest("native", identity[0], vars(actor)),
        )
        visibility, params = store._candidate_scope_sql(actor)
        stages = store._candidate_policy_stages(
            "m.status='active'", store._temporal_eligibility_sql()
        )
        policy = " AND ".join(expr for _, expr in stages)
        now = store.clock(db)
        result = []
        for ident in ids:
            row = db.execute(
                f"""SELECT m.* FROM memories m WHERE m.id=? AND m.workspace=?
                AND {visibility} AND {policy} AND m.stale_status IN ('current','revalidated')
                AND (m.conflict_status IS NULL OR m.conflict_status='resolved_winner')""",
                (ident, store.workspace, *params, now, now, now, 1),
            ).fetchone()
            if not row or (
                consent
                and capture_consent.reason(consent, category=row["category"])
            ):
                if partial:
                    continue
                raise _Unavailable
            if not support_decision(
                dict(row),
                threshold=store.support_threshold,
                threshold_version=store.threshold_version,
                applicable_revision=True,
            ).supported:
                if partial:
                    continue
                raise _Unavailable
            if store.freshness_policy.assess(dict(row), as_of=now)[
                "freshness_suppressed"
            ]:
                if partial:
                    continue
                raise _Unavailable
            revision = _digest(
                scope,
                *(
                    row[k]
                    for k in (
                        "id",
                        "content",
                        "source",
                        "category",
                        "created_at",
                        "t_valid",
                        "t_invalid",
                        "provenance_ref",
                        "provenance_version",
                        "provenance_hash",
                        "stale_source_version",
                        "stale_source_hash",
                        "visibility",
                        "owner_agent",
                        "owner_deployment",
                    )
                ),
            )
            result.append(dict(id=ident, revision=revision, content=row["content"]))
            if times is not None:
                # Bound to ``revision``: created_at, t_valid and t_invalid are digest inputs.
                times[ident] = dict(
                    occurred_at=row["t_valid"] or row["created_at"], expires_at=row["t_invalid"]
                )
        return scope, result

    def snapshot(self, ids, *, partial=False):
        return self.snapshot_times(ids, partial=partial)[:2]

    def snapshot_times(self, ids, *, partial=False):
        """One read session: (scope, rows, {id: stored times}). Times are source facts only."""
        store = self._store
        times = {}
        with store.read_session(), store.read_connection() as db:
            credentials = CredentialRegistry(store)
            actor = credentials.authenticate(self._token, store.workspace)
            credentials.authorize(actor, "read", store.workspace)
            scope, rows = self._snapshot_rows(
                db, store, actor, ids, partial=partial, times=times
            )
        return scope, rows, times

    def select(self, query, budget, principal=None, *, hook=False):
        """Read-only ordered selection; never touches a sidecar or binds state."""
        store = self._store
        token = self._token if principal is None else principal
        max_ids, _, _, _ = _validate_budget(budget, hook=hook)
        deadline = monotonic() + HOOK_DEADLINE_MS / 1000 if hook else None

        def authorize():
            credentials = CredentialRegistry(store)
            actor = credentials.authenticate(token, store.workspace)
            credentials.authorize(actor, "read", store.workspace)
            if deadline is not None and monotonic() >= deadline:
                raise TimeoutError
            return actor

        def progress():
            return int(monotonic() >= deadline)

        def rank():
            with store.read_session():
                actor = authorize()
                with store.read_connection() as db:
                    if deadline is not None:
                        db.set_progress_handler(progress, 1000)
                    try:
                        candidate_limit = min(1000, max(64, max_ids * 4))
                        rows = store.search(
                            query,
                            limit=candidate_limit,
                            principal=actor,
                            prefetch=False,
                        )
                        if deadline is not None and monotonic() >= deadline:
                            raise TimeoutError
                        ids = [row["id"] for row in rows]
                        scope, records = self._snapshot_rows(
                            db, store, actor, ids, partial=True
                        )
                        if deadline is not None and monotonic() >= deadline:
                            raise TimeoutError
                        by_id = {row["id"]: row for row in records}
                        candidates = []
                        for row in rows:
                            if deadline is not None and monotonic() >= deadline:
                                raise TimeoutError
                            record = by_id.get(row["id"])
                            if record is None:
                                continue
                            candidates.append(
                                {
                                    "id": record["id"],
                                    "revision": record["revision"],
                                    "content": record["content"],
                                    "score": row.get("score"),
                                    "lexical_match_score": row.get("lexical_match_score"),
                                    "support_score": row.get("support_score"),
                                }
                            )
                        consent_present = db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='capture_consent_events'"
                        ).fetchone() is not None
                        selection = _select_candidates(
                            query,
                            budget,
                            _scope_info(self, scope),
                            _native_filters(store, consent_present),
                            candidates,
                            hook=hook,
                            candidate_saturated=len(candidates) >= candidate_limit,
                        )
                        return selection, scope, records
                    finally:
                        if deadline is not None:
                            db.set_progress_handler(None, 0)

        try:
            initial_scope = None
            for attempt in range(2):
                selection, scope, records = rank()
                if initial_scope is None:
                    initial_scope = scope
                if scope != initial_scope:
                    raise _Unavailable
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError
                # A writer may have committed while ranking held its snapshot.
                # Even omitted rows affect search ranks, truncation and the digest.
                with store.read_session(), store.read_connection() as db:
                    if deadline is not None:
                        db.set_progress_handler(progress, 1000)
                    try:
                        fresh_scope, fresh = self._snapshot_rows(
                            db, store, authorize(), [row["id"] for row in records], partial=True
                        )
                    finally:
                        if deadline is not None:
                            db.set_progress_handler(None, 0)
                if deadline is not None and monotonic() >= deadline:
                    raise TimeoutError
                if fresh_scope != scope:
                    raise _Unavailable
                if fresh == records:
                    return selection
                if hook or attempt:
                    raise _Unavailable
        except Exception:
            if hook:
                return {"status": "unavailable"}
            raise

    def fused_candidates(self, query, limit=5, *, lanes=None, abstain=False):
        """Return bounded, scope-first native lexical candidates (experimental)."""
        if type(abstain) is not bool:
            raise ValueError("abstain must be a boolean")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 5:
            raise ValueError("limit must be between 1 and 5")
        supported = ("lexical", "bsc", "entity", "dense", "temporal")
        active = frozenset(supported if lanes is None else lanes)
        if not active or not active.issubset(supported):
            raise ValueError("invalid retrieval lanes")
        if len(query) > 4096:
            raise ValueError("query exceeds fusion budget")
        from .fused_structured import normalize_dates

        dated_query = normalize_dates(" ".join(query.split())) if abstain else query
        # An unqualified calendar lookup asks for event metadata, not textual
        # similarity. Subject-specific questions still require semantic support.
        calendar_only = abstain and "temporal" in active and bool(re.fullmatch(
            r"(?:(?:what (?:happened|occurred)|(?:list |show )?events?) (?:on |for )?)?"
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[?.]?", " ".join(query.casefold().split())
        ))
        action = re.fullmatch(
            r"what (started|began|ended|finished) on [0-9]{4}-[0-9]{2}-[0-9]{2}[?.]?",
            dated_query.casefold(),
        ) if abstain and "temporal" in active else None
        if action:
            calendar_only = True
            verbs = ({"started", "began"} if action[1] in {"started", "began"}
                     else {"ended", "finished"})
        tokens = set(query_support_tokens(query))
        if not tokens and not calendar_only:
            return {"status": "abstained", "results": []} if abstain else []
        store = self._store
        deadline = monotonic() + HOOK_DEADLINE_MS / 1000

        def check_time():
            if monotonic() >= deadline:
                raise TimeoutError

        dense_encoder = None
        dense_unavailable = False

        def collect():
            nonlocal dense_encoder, dense_unavailable
            with store.read_session(), store.read_connection() as db:
                credentials = CredentialRegistry(store)
                actor = credentials.authenticate(self._token, store.workspace)
                credentials.authorize(actor, "read", store.workspace)
                db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
                try:
                    visibility, params = store._candidate_scope_sql(actor)
                    stages = store._candidate_policy_stages(
                        "m.status='active'", store._temporal_eligibility_sql()
                    )
                    policy = " AND ".join(expr for _, expr in stages)
                    now = store.clock(db)
                    cursor = db.execute(
                        f"SELECT m.id FROM memories m WHERE m.workspace=? AND {visibility} "
                        f"AND {policy} AND m.stale_status IN ('current','revalidated') "
                        "AND (m.conflict_status IS NULL OR m.conflict_status='resolved_winner') "
                        "ORDER BY m.id",
                        (store.workspace, *params, now, now, now, 1),
                    )
                    eligible, eligible_times, scope = [], {}, None
                    while batch := cursor.fetchmany(128):
                        check_time()
                        row_times = {}
                        scope, rows = self._snapshot_rows(
                            db, store, actor, [item[0] for item in batch],
                            partial=True, times=row_times,
                        )
                        if rows:
                            eligible.extend(rows)
                            eligible_times.update(row_times)
                            if len(eligible) > 128:
                                return scope, None
                    from .domains.bsc.native_hms import score_candidates
                    bsc_rows = score_candidates(
                        query,
                        [{"id": row["id"], "content": row["content"]} for row in eligible],
                        store=store,
                    ) if "bsc" in active else []
                    check_time()
                    entity_names = {}
                    if eligible and "entity" in active:
                        marks = ",".join("?" for _ in eligible)
                        for entity_row in db.execute(
                            f"SELECT memory_id,entity_name FROM memory_entities "
                            f"WHERE memory_id IN ({marks}) ORDER BY memory_id,entity_name",
                            tuple(row["id"] for row in eligible),
                        ):
                            entity_names.setdefault(entity_row["memory_id"], []).append(
                                entity_row["entity_name"]
                            )
                    check_time()
                    dense_scores = {}
                    dense_vectors = {}
                    if not dense_unavailable and "dense" in active:
                        try:
                            from .domains.cognition.cog_token import (
                                OnnxMiniLMEncoder,
                                default_model_dir,
                            )
                            model_dir = Path(default_model_dir()).resolve()
                            encoder_key = (str(model_dir), OnnxMiniLMEncoder.name)
                            if self._fused_dense_encoder_key != encoder_key:
                                self._fused_dense_encoder = None
                                self._fused_dense_encoder_key = encoder_key
                            if self._fused_dense_encoder is None:
                                self._fused_dense_encoder = OnnxMiniLMEncoder(str(model_dir), reuse_session=True)
                            dense_encoder = self._fused_dense_encoder
                            dense_query = _canonical_causal_query(query, eligible) if abstain else query
                            texts = [dense_query, *(row["content"] for row in eligible)]
                            encoded = (_encode_by_length(dense_encoder, texts, check_time)
                                       if abstain else dense_encoder.encode(texts))
                            pooled = [_pooled_embedding(item) for item in encoded]
                            query_vector = pooled[0]
                            if query_vector is not None:
                                for row, vector in zip(eligible, pooled[1:], strict=True):
                                    if vector is not None:
                                        dense_vectors[row["id"]] = vector
                                        dense_scores[row["id"]] = float(query_vector @ vector)
                        except Exception:
                            dense_unavailable = True
                            dense_encoder = None
                    check_time()
                    import re
                    from .fused_structured import (
                        event_window, within_window,
                        join_two_record_evidence,
                        calendar_action_supported,
                        structured_candidates,
                    )
                    from .fused_relations import (
                        cause_remedy_evidence, cause_remedy_request, measurement_pair, retrieve_two_hop,
                        selected_container_pair, storage_evidence, three_hop_evidence,
                    )
                    requested_dates = set(
                        re.findall(r"\b\d{4}-\d{2}-\d{2}\b", dated_query)
                    )
                    window = event_window(dated_query) if abstain and requested_dates else None
                    temporal_ranked = []
                    if requested_dates and "temporal" in active:
                        for row in eligible:
                            occurred_at = eligible_times.get(row["id"], {}).get(
                                "occurred_at", ""
                            )
                            if window is not None:
                                if isinstance(occurred_at, str) and within_window(window, occurred_at[:10]):
                                    temporal_ranked.append((row["id"], occurred_at[:10]))
                                continue
                            matched = next(
                                (date for date in sorted(requested_dates)
                                 if isinstance(occurred_at, str)
                                 and occurred_at.startswith(date)),
                                None,
                            )
                            if matched is not None:
                                # Unsupported actions must not consume the temporal lane cap.
                                if action and not calendar_action_supported(row["content"], verbs, matched):
                                    continue
                                temporal_ranked.append((row["id"], matched))
                    if window:
                        temporal_ranked.sort(key=lambda item: item[1], reverse=window[0] in {"before", "as of"})
                    temporal_ranked = temporal_ranked[:64]
                    temporal_ranks = {
                        ident: rank for rank, (ident, _) in enumerate(temporal_ranked, 1)
                    }
                    dense_ranked = sorted(
                        dense_scores.items(), key=lambda item: (-item[1], item[0])
                    )[:64]
                    dense_ranks = {
                        ident: rank for rank, (ident, _) in enumerate(dense_ranked, 1)
                    }
                    from .retrieval import entity_match
                    entity_ranked = [
                        (row["id"], 1.0) for row in eligible
                        if entity_match(query, entity_names.get(row["id"], []))
                    ][:64]
                    entity_ranks = {
                        ident: rank for rank, (ident, _) in enumerate(entity_ranked, 1)
                    }
                    entity_scores = dict(entity_ranked)
                    lexical_ranked = []
                    for row in eligible:
                        check_time()
                        overlap = tokens & set(query_support_tokens(row["content"]))
                        if overlap and "lexical" in active:
                            lexical_ranked.append((row["id"], len(overlap) / len(tokens)))
                    lexical_ranked.sort(key=lambda item: (-item[1], item[0]))
                    lexical_ranked = lexical_ranked[:64]
                    bsc_ranked = []
                    if bsc_rows and bsc_rows[0].get("native_hms_status") == "scored":
                        bsc_ranked = sorted(
                            ((row["id"], row["bsc_similarity"]) for row in bsc_rows),
                            key=lambda item: (-item[1], item[0]),
                        )[:64]
                    lane_sequences = [
                        [ident for ident, _ in lexical_ranked],
                        [ident for ident, _ in bsc_ranked],
                        [ident for ident, _ in entity_ranked],
                        [ident for ident, _ in dense_ranked],
                        [ident for ident, _ in temporal_ranked],
                    ]
                    union_ids, seen_ids = [], set()
                    for rank in range(64):
                        for lane in lane_sequences:
                            if rank < len(lane) and lane[rank] not in seen_ids:
                                union_ids.append(lane[rank])
                                seen_ids.add(lane[rank])
                                if len(union_ids) == 128:
                                    break
                        if len(union_ids) == 128:
                            break
                    lexical_scores = dict(lexical_ranked)
                    bsc_scores = dict(bsc_ranked)
                    dense_scores = dict(dense_ranked)
                    temporal_scores = dict(temporal_ranked)
                    lexical_ranks = {ident: rank for rank, (ident, _) in enumerate(lexical_ranked, 1)}
                    bsc_ranks = {ident: rank for rank, (ident, _) in enumerate(bsc_ranked, 1)}
                    by_id = {row["id"]: row for row in eligible}
                    fused = []
                    for ident in union_ids:
                        row = by_id[ident]
                        sources = []
                        if ident in lexical_ranks:
                            sources.append("lexical")
                        if ident in bsc_ranks:
                            sources.append("bsc")
                        if ident in entity_ranks:
                            sources.append("entity")
                        if ident in dense_ranks:
                            sources.append("dense")
                        if ident in temporal_ranks:
                            sources.append("temporal")
                        candidate = {
                            "id": ident,
                            "revision": row["revision"],
                            "content": row["content"],
                            "candidate_sources": sources,
                            "lane_status": {
                                lane: ("disabled" if lane not in active else
                                       "unavailable" if (lane == "dense" and dense_unavailable)
                                       or (lane == "bsc" and not bsc_ranked) else "available")
                                for lane in supported
                            },
                        }
                        if ident in lexical_scores:
                            candidate["lexical_match_score"] = lexical_scores[ident]
                        if ident in entity_scores:
                            candidate["entity_match_score"] = entity_scores[ident]
                        if ident in bsc_scores:
                            candidate["bsc_similarity"] = bsc_scores[ident]
                            candidate["bsc_dimensions"] = 8192
                            candidate["native_hms_status"] = "scored"
                        if ident in dense_scores:
                            candidate["dense_similarity"] = dense_scores[ident]
                        if ident in temporal_scores:
                            candidate["temporal_evidence"] = temporal_scores[ident]
                        fused.append(candidate)
                    if calendar_only:
                        fused = [row for row in fused if "temporal_evidence" in row]
                    selected = fused[:limit]
                    if abstain and not calendar_only:
                        if dense_unavailable:
                            raise _Unavailable
                        structured = structured_candidates(query, fused, active)
                        check_time()
                        if structured is not None:
                            return scope, structured[:limit]
                        if "dense" not in active:
                            raise _Unavailable
                        check_time()
                        # Compose only from actual fused rows. Preserve lane and
                        # scoring metadata so the existing snapshot revalidation applies.
                        triple = three_hop_evidence(query, fused, active, check_time=check_time)
                        check_time()
                        if triple is not None:
                            return scope, triple if len(triple) == 3 and limit >= 3 else []
                        storage = storage_evidence(query, fused, active, check_time=check_time)
                        check_time()
                        if storage is not None:
                            if len(storage) != 1:
                                return scope, storage if len(storage) <= limit else []
                            # A direct assertion must still pass ordinary dense admission.
                            fused = storage
                        for resolve in (measurement_pair, selected_container_pair):
                            pair = resolve(query, fused[:128])
                            if pair is not None:
                                return scope, pair if limit >= 2 else []
                        request = cause_remedy_request(query)
                        if request is None:
                            chain = retrieve_two_hop(query, fused[:128], max_rows=128)
                            if len(chain) == 2 and limit >= 2:
                                return scope, chain[:limit]
                            chain = join_two_record_evidence(query, fused, max_candidates=16)
                            if len(chain) == 2 and limit >= 2:
                                return scope, chain[:limit]
                        try:
                            # Reserve a bounded refill window before applying the caller's limit.
                            selected = list(_dense_witnesses(dense_query, fused[:16], dense_encoder, dense_vectors))
                            rejected = _topic_only_hits(
                                dense_query, selected, dense_encoder, dense_vectors, check_time
                            )
                        except Exception as exc:
                            raise _Unavailable from exc
                        check_time()
                        selected = [row for row in selected if row["id"] not in rejected]
                        if request is not None:
                            dependent = cause_remedy_evidence(
                                request, selected, contradiction_candidates=fused[:128]
                            )
                            check_time()
                            return scope, dependent if len(dependent) <= limit else []
                        selected = _rank_location_evidence(query, selected)[:limit]
                    return scope, selected
                finally:
                    db.set_progress_handler(None, 0)

        try:
            for attempt in range(2):
                scope, selected = collect()
                if selected is None:
                    return {"status": "unavailable"}
                if not selected:
                    return {"status": "abstained", "results": []} if abstain else []
                check_time()
                fresh_scope, fresh, _ = self.snapshot_times(
                    [row["id"] for row in selected], partial=True
                )
                check_time()
                fresh_by_id = {row["id"]: row for row in fresh}
                if (fresh_scope == scope and len(fresh_by_id) == len(selected)
                        and all(fresh_by_id[r["id"]]["revision"] == r["revision"] for r in selected)):
                    if abstain:
                        return {"status": "supported", "results": selected}
                    return selected
                if attempt:
                    return {"status": "unavailable"}
        except (AuthenticationError, PermissionError, AuthorityClientError, _Unavailable,
                TimeoutError, sqlite3.Error):
            return {"status": "unavailable"}
        return {"status": "unavailable"}

class ExactMetadataUnavailable(AuthorityClientError):
    """Bridge capability or concrete authority identity could not be established."""


class Authority:
    """Read-role MCP only. Inspect supplies scope and content, not temporal eligibility."""

    def __init__(self, endpoint, namespace, workspace, read_token, *, exact_bridge=False):
        from threading import Lock

        self._client = AuthorityClient(endpoint, namespace, workspace, read_token)
        self._scope = (namespace, workspace, _digest("authority", endpoint, read_token))
        self._exact_bridge = exact_bridge
        self._identity = None
        self._identity_lock = Lock()

    def _preflight(self):
        if not self._exact_bridge:
            self._client.health()
            return
        identity = self._client.cognition_identity()
        if identity is None:
            raise ExactMetadataUnavailable('exact metadata unavailable')
        with self._identity_lock:
            if self._identity is None:
                self._identity = identity
                self._scope = (*self._scope[:2], _digest(self._scope, identity))
            elif self._identity != identity:
                raise ExactMetadataUnavailable('authority identity changed')

    def snapshot(self, ids, *, partial=False, _ranked=None):
        return self.snapshot_times(ids, partial=partial, _ranked=_ranked)[:2]

    def snapshot_times(self, ids, *, partial=False, _ranked=None):
        """Return active retained rows plus their exact revision-bound time fields."""
        client = self._client
        self._preflight()
        rows = []
        windows = []
        times = {}
        for ident in ids:
            try:
                row = client.inspect(ident)
            except AuthorityClientError:
                # A healthy service can still have an unavailable inspect route.
                # Only a scoped, explicit negative response permits invalidation.
                if not partial:
                    raise
                client.health()
                proof = client.call('memory_inspect', {'id': ident, 'retention_only': True})
                if (isinstance(proof, dict) and set(proof) == {'id', 'retained'}
                        and proof['id'] == ident and proof['retained'] is False):
                    continue
                raise
            # Only explicit negative evidence can be skipped. RPC refusals,
            # malformed snapshots and unavailable revision tools fail closed.
            if (
                not isinstance(row, dict)
                or row.get("id", ident) != ident
                or "error" in row
            ):
                raise _Unavailable
            if partial and row.get("status") in (
                "forgotten",
                "deleted",
                "expired",
                "superseded",
                "not_found",
                "revoked",
            ):
                continue
            revision = row.get("revision")
            if (
                row.get("id") != ident
                or not isinstance(row.get("namespace"), str)
                or not row["namespace"]
                or not isinstance(row.get("workspace"), str)
                or not row["workspace"]
                or type(revision) is not int
                or revision < 1
                or row.get("status") != "active"
                or row.get("conflict_status", "missing")
                not in (None, "resolved_winner")
                or row.get("category")
                not in ("general", "user_pref", "fact", "procedure", "preference")
                or not isinstance(row.get("source"), str)
                or row["source"] in ("", "canary")
                or not isinstance(row.get("content"), str)
                or not row["content"].strip()
            ):
                raise _Unavailable
            if (
                row["namespace"] != client.namespace
                or row["workspace"] != client.workspace
            ):
                if partial:
                    continue
                raise _Unavailable
            if _ranked is not None and revision != _ranked[ident]:
                raise _RankingChanged
            selected = client.select_retained_revision(ident, revision=revision)
            digest = hashlib.sha256(row["content"].encode()).hexdigest()
            fields = ("id", "revision", "updated_at", "source", "status", "category")
            if (
                any(k not in row or row[k] != selected.get(k) for k in fields)
                or type(selected.get("revision")) is not int
                or selected.get("content_sha256") != digest
                or "t_invalid" not in selected
            ):
                raise _Unavailable
            start = instant_value(selected.get("t_valid"))
            end = instant_value(selected["t_invalid"])
            now = instant_value(datetime.now(timezone.utc).isoformat())
            if start is None or (selected["t_invalid"] is not None and end is None):
                raise _Unavailable
            if start > now or (end is not None and end <= now):
                if partial:
                    continue
                raise _Unavailable
            rows.append(
                dict(
                    id=ident,
                    revision=_digest(self._scope, selected),
                    content=row["content"],
                )
            )
            times[ident] = dict(occurred_at=selected.get("t_valid"),
                                expires_at=selected.get("t_invalid"))
            windows.append((start, end))
        if self._exact_bridge:
            self._preflight()
            # One final temporal observation after sequential metadata reads.
            # It does not turn the remote reads into an atomic index snapshot.
            cutoff = instant_value(datetime.now(timezone.utc).isoformat())
            current = [row for row, (start, end) in zip(rows, windows, strict=True)
                       if start <= cutoff and (end is None or end > cutoff)]
            if not partial and len(current) != len(rows):
                raise _Unavailable
            current_ids = {row["id"] for row in current}
            rows = current
            times = {ident: value for ident, value in times.items() if ident in current_ids}
        return self._scope, rows, times

    def project_predecessor(self, tip, project):
        """Read one retained historical citation for a separately authorized overview.

        Never called by ordinary selection. The project label is a relevance
        check, not an access grant. Do not cross gaps in the revision chain.
        """
        if not self._exact_bridge:
            raise _Unavailable
        if not isinstance(project, str) or not project.strip() or len(project) > 96:
            return None
        label = re.compile(rf"(?<!\w){re.escape(project)}(?!\w)", re.IGNORECASE)
        ident = tip["id"]
        scope, current, times = self.snapshot_times([ident])
        if current != [tip]:
            raise _Unavailable
        if not label.search(tip["content"]):
            return None
        record = self._client.inspect(ident)
        number = record.get("revision")
        if (type(number) is not int or number < 1 or record.get("id") != ident
                or (record.get("namespace"), record.get("workspace")) != scope[:2]
                or record.get("content") != tip["content"] or record.get("status") != "active"
                or record.get("conflict_status", "missing") not in (None, "resolved_winner")):
            raise _Unavailable
        if number == 1:
            return None
        history = record.get("history")
        if not isinstance(history, list):
            raise _Unavailable
        matches = [row for row in history if isinstance(row, dict) and row.get("revision") == number - 1]
        if not matches:
            return None
        prior = matches[0]
        if len(matches) != 1 or type(prior["revision"]) is not int:
            raise _Unavailable
        content = prior.get("content")
        if (prior.get("redacted") or not isinstance(content, str) or not label.search(content)
                or prior.get("category") != record.get("category")
                or not isinstance(prior.get("source"), str) or prior["source"] in ("", "canary")):
            return None
        selected = self._client.select_retained_revision(ident, revision=number - 1)
        start = instant_value(selected.get("t_valid"))
        end = instant_value(selected.get("t_invalid"))
        if (selected.get("id") != ident or selected.get("status") != "superseded"
                or type(selected.get("revision")) is not int
                or any(k not in prior or selected.get(k) != prior[k]
                       for k in ("revision", "updated_at", "source", "category"))
                or selected.get("content_sha256") != hashlib.sha256(content.encode()).hexdigest()
                or start is None or end is None or start >= end
                or end != instant_value(times[ident]["occurred_at"])):
            raise _Unavailable
        if self.snapshot_times([ident]) != (scope, current, times):
            raise _Unavailable
        if self._client.select_retained_revision(ident, revision=number - 1) != selected:
            raise _Unavailable
        # A new correction can leave the old metadata intact but move the tip.
        # Recheck the tip and visible history together after the last prior read.
        if self._client.inspect(ident) != record:
            raise _Unavailable
        self._preflight()
        return dict(id=ident, revision=_digest(scope, selected), content=content,
                    status="superseded", t_valid=selected["t_valid"], t_invalid=selected["t_invalid"])

    def select(self, query, budget, principal=None, *, hook=False):
        """Read-only ordered selection over the authority read credential."""
        if principal is not None:
            raise ValueError("authority selection uses its bound read credential")
        client = self._client
        max_ids, _, _, _ = _validate_budget(budget, hook=hook)
        try:
            self._preflight()
            search_limit = min(20, max_ids)
            for attempt in range(2):
                response = client.search_hybrid(
                    query, limit=search_limit, prefetch=False
                )
                rows = response.get("results") if isinstance(response, dict) else None
                if not isinstance(rows, list) or len(rows) > search_limit:
                    raise _Unavailable
                ids = [row.get("id") for row in rows if isinstance(row, dict)]
                if (
                    len(ids) != len(rows)
                    or any(not isinstance(ident, str) or not ident.strip() for ident in ids)
                    or len(set(ids)) != len(ids)
                ):
                    raise _Unavailable
                if any(type(row.get("revision")) is not int or row["revision"] < 1 for row in rows):
                    raise _Unavailable
                ranked = {row["id"]: row["revision"] for row in rows}
                try:
                    scope, records = self.snapshot(ids, partial=True, _ranked=ranked)
                except _RankingChanged:
                    # A corrected body never earned the old revision's position.
                    if hook or attempt:
                        raise _Unavailable from None
                    continue
                by_id = {row["id"]: row for row in records}
                if len(ids) < search_limit or all(ident in by_id for ident in ids):
                    break
                # A withdrawn hit on a full page may have displaced a live one.
                # Retry once outside hooks; never expose a hidden-hit count.
                if hook or attempt:
                    raise _Unavailable
            candidates = []
            query_terms = set(query_support_tokens(query))
            for ident in ids:
                record = by_id.get(ident)
                if record is None:
                    continue
                content_terms = set(query_support_tokens(record["content"]))
                lexical_score = (
                    len(query_terms & content_terms) / max(1, len(query_terms))
                    if query_terms
                    else 0.0
                )
                candidates.append(
                    {
                        "id": record["id"],
                        "revision": record["revision"],
                        "content": record["content"],
                        "lexical_match_score": lexical_score,
                        "support_score": 1.0,
                    }
                )
            return _select_candidates(
                query,
                budget,
                _scope_info(self, scope),
                _authority_filters(),
                candidates,
                hook=hook,
                candidate_saturated=len(candidates) >= 20,
            )
        except Exception:
            if hook:
                return {"status": "unavailable"}
            raise


def sidecar(directory):
    """Open a dedicated private POSIX directory under a trusted parent. Caller closes."""
    root = Path(directory).absolute()
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PermissionError("private directory required")
    path = root / "cognition.db"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise PermissionError("private regular file required")
    finally:
        os.close(fd)
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        return db
    except BaseException:
        db.close()
        raise


def _manifest(db):
    tables = [
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
    ]
    if not tables:
        return None, []
    if "cog_binding" not in tables or any(
        not re.fullmatch(r"cog_[a-z0-9_]+", t) for t in tables
    ):
        raise ValueError("dedicated sidecar required")
    return db.execute("SELECT owner,refs FROM cog_binding").fetchone(), tables


def _dispatch(db, source, op, data, session):
    binding, tables = _manifest(db)
    if op == "bind":
        if tables:
            raise ValueError("forget existing working set before binding")
        ids = _validate_bind_ids(data["ids"])
        selection = data.get("selection")
        if selection is not None:
            scope, records = validate_bind_selection(source, ids, selection)
        else:
            scope, records = source.snapshot(ids)
        refs = list(map(_ref, records))
        db.execute("CREATE TABLE cog_binding(owner TEXT NOT NULL,refs TEXT NOT NULL)")
        db.execute(
            "INSERT INTO cog_binding VALUES(?,?)", (_digest(scope), json.dumps(refs))
        )
        if source.snapshot(ids) != (scope, records):
            raise _Unavailable
        return {"refs": refs}

    if not binding:
        raise ValueError("bind a working set first")
    # A mismatched endpoint must never receive even the IDs of this set.
    owner, _ = source.snapshot([])
    if binding[0] != _digest(owner):
        raise PermissionError("different sidecar owner")
    if op == "forget":
        for table in tables:
            db.execute(f'DROP TABLE "{table}"')  # strict identifier allowlist above
        return {"status": "forgotten"}
    pinned = json.loads(binding[1])
    ids = [r["id"] for r in pinned]

    # Only these operations can rebuild safely from a subset. Never retry a
    # mutation or redact a completed aggregate/ranking in place.
    subset = op in (
        "practice.assess",
        "episodes.recall",
        "episodes.separate",
        "token.search",
    )

    def eligible():
        scope, live = source.snapshot(ids, partial=True)
        if binding[0] != _digest(scope):
            raise PermissionError("different sidecar owner")
        records = [row for row in live if _ref(row) in pinned]
        if not subset and list(map(_ref, records)) != pinned:
            raise _Invalidated(scope, records)
        return scope, records

    snapshot = eligible()
    for _ in range(2 if subset else 1):
        if op == "token.search" and len(snapshot[1]) < len(pinned):
            # Filtering rows cannot undo a missing member's contribution to
            # the shared mean or centroids. Retire them before ranking.
            _retire_partitions(db, tables)
        result = (
            {"refs": pinned}
            if op == "refs"
            else _apply(db, *snapshot, op, data, session)
        )
        checked = eligible()
        if checked == snapshot:
            if len(checked[1]) < len(pinned):
                _prune_tokens(db, *checked)
            return result
        snapshot = checked
    raise _Unavailable


def _retire_partitions(db, tables):
    from . import cog_token

    # The dedicated database holds exactly one authenticated binding.
    for table in (cog_token.TABLE_SEM, cog_token.TABLE_SEMMETA):
        if table in tables:
            db.execute(f"DELETE FROM {table}")


def _prune_tokens(db, scope, records):
    from . import cog_token

    tables = _manifest(db)[1]
    if cog_token.TABLE_DOC in tables:
        _retire_partitions(db, tables)
        _token(db, scope, "cleanup", dict(records=records, authoritative_full=True))


# Pre-existing MiniLM calibration, not fitted to the bounded evaluation.
_SEMANTIC_TAU = 0.6808
_OPTIONS = "query valid_at known_at semantic plan"
_FIELDS = {
    "bind": "ids selection",
    "refs": "",
    "forget": "",
    "timeline.put": "key ref valid_from valid_to expected_revision",
    "timeline.query": "valid_at known_at",
    "timeline.range": "valid_from valid_to known_from known_to",
    "timeline.retract": "key",
    "episodes.event_append": "events",
    "episodes.rebuild": "",
    "episodes.recall": "levels limit project_limit events_per_unit similarity_threshold",
    "episodes.separate": "similarity_threshold",
    "practice.put_procedure": "procedure_id version procedure",
    "practice.get_procedure": "procedure_id version",
    "practice.record_outcome": "procedure_id version observation",
    "practice.get_outcome": "procedure_id version attempt_id",
    "practice.assess": "procedure_id version context",
    "token.index": "semantic",
    "token.search": "query k min_score explain candidates semantic abstain",
    "retrieve": _OPTIONS + " max_routes max_candidates timeout_ms limit",
    "feedback": _OPTIONS + " channel event_id helpful ref",
    "undo": "event_id",
    "transition": "event_id source target",
    "prefetch": "source min_support limit",
}
_WRITES = {
    "bind",
    "forget",
    "timeline.put",
    "timeline.retract",
    "episodes.event_append",
    "episodes.rebuild",
    "practice.put_procedure",
    "practice.record_outcome",
    "token.index",
    "feedback",
    "undo",
    "transition",
}


def _token(db, scope, op, data):
    from . import cog_token

    result = cog_token.dispatch(
        db, scope, op, dict(data, encoder=cog_token.OnnxMiniLMEncoder.name)
    )
    if not result["ok"]:
        raise ValueError(result["error"])
    return result


def _route(db, scope, records, op, data):
    from . import cog_episodes, cog_router, cog_practice, cog_timeline
    from time import monotonic

    evidence = {}

    def lexical(query, quota):
        terms = set(re.findall(r"\w+", query.casefold()))
        scored = [
            (len(terms.intersection(re.findall(r"\w+", r["content"].casefold()))), r)
            for r in records
        ]
        return [
            _ref(r) for score, r in sorted(scored, key=lambda item: -item[0]) if score
        ]

    def episodes(query, quota):
        units = cog_episodes.dispatch(db, scope, "recall", {"records": records})[
            "units"
        ]
        terms = set(re.findall(r"\w+", query.casefold()))
        return [
            ref
            for unit in units
            if terms.intersection(re.findall(r"\w+", unit["summary"].casefold()))
            for ref in unit["citations"]
        ]

    def temporal(query, quota):
        point = {k: data[k] for k in ("valid_at", "known_at") if k in data}
        facts = cog_timeline.dispatch(db, scope, "query", point)["facts"]
        return [
            f["value"]
            for f in sorted(facts, key=lambda f: f["valid_from"], reverse=True)
        ]

    def practice(query, quota):
        plan = data["plan"]
        if not isinstance(plan, dict) or set(plan) != {
            "procedure_id",
            "version",
            "context",
        }:
            raise ValueError("expected a versioned plan with context")
        assessment = cog_practice.dispatch(
            db, scope, "assess", dict(plan, records=records)
        )
        if not assessment.get("preconditions_met"):
            return []
        proc = cog_practice.dispatch(
            db,
            scope,
            "get_procedure",
            dict(
                records=records,
                procedure_id=plan["procedure_id"],
                version=plan["version"],
            ),
        )["procedure"]
        return proc["refs"] + [
            r
            for b in assessment["branches"]
            for obs in b["observations"]
            for r in obs["refs"]
        ]

    def semantic(query, quota):
        hits = _token(
            db,
            scope,
            "search_bounded",
            dict(records=records, query=query, k=min(5, quota)),
        )
        # Gate each automatic contribution, not just the top hit. Direct
        # token.search remains an explicit ranking with optional min_score.
        return [hit["ref"] for hit in hits["results"] if hit["score"] > _SEMANTIC_TAU]

    def provider(name, fn):
        def fetch(owner, query, quota, deadline):
            refs = fn(query, quota)[:quota]
            if monotonic() >= deadline:
                raise TimeoutError
            evidence[name] = refs
            return refs

        return fetch

    channels = {"lexical": lexical, "episodes": episodes}
    if "valid_at" in data:
        channels["temporal"] = temporal
    if "plan" in data:
        channels["practice"] = practice
    if type(data.get("semantic", False)) is not bool:
        raise ValueError("semantic must be boolean")
    if data.get("semantic"):
        channels["semantic"] = semantic
    if op == "feedback":
        name = data["channel"]
        if name not in channels:
            raise ValueError("unavailable channel")
        channels = {name: channels[name]}
    providers = {name: provider(name, fn) for name, fn in channels.items()}
    result = cog_router.retrieve(db, scope, dict(data, records=records), providers)
    if op == "feedback":
        if data["ref"] not in result["refs"]:
            raise ValueError("no matching provider result")
        return cog_router.dispatch(
            db, scope, op, dict(data, records=records, confirmed=True)
        )
    result["evidence"] = {
        name: [r for r in refs if r in result["refs"]]
        for name, refs in evidence.items()
    }
    return result


def _apply(db, scope, records, op, data, session):
    from . import cog_episodes, cog_practice, cog_router, cog_timeline

    group, _, action = op.partition(".")
    if group == "timeline":
        if action == "put":
            data = dict(data)
            ref = data.pop("ref")
            if ref not in list(map(_ref, records)):
                raise ValueError("invalid reference")
            data["value"] = ref
        return cog_timeline.dispatch(db, scope, action, data)
    payload = dict(data, records=records)
    if group == "episodes":
        return cog_episodes.dispatch(db, scope, action, payload)
    if group == "practice":
        return cog_practice.dispatch(db, scope, action, payload)
    if group == "token":
        if action != "search":
            return _token(db, scope, action, payload)
        # Search never scans all vectors: either the bounded inverted-index
        # path, or an explicit caller list of at most 10 candidate refs.
        if "candidates" in payload:
            if "semantic" in payload or "abstain" in payload:
                raise ValueError("explicit candidates do not support semantic discovery or abstention")
            listed = payload["candidates"]
            if not isinstance(listed, list) or len(listed) > 10:
                raise ValueError("at most 10 candidates")
            return _token(db, scope, "search", payload)
        return _token(db, scope, "search_bounded", payload)
    if op in ("retrieve", "feedback"):
        result = _route(db, scope, records, op, data)
    else:
        result = cog_router.dispatch(
            db, scope, op, dict(payload, session=session, confirmed=op in _WRITES)
        )
    if "refs" in result:
        current = {r["id"]: r for r in records}
        result["items"] = [current[r["id"]] for r in result["refs"]]
    return result


def run(db, source, op, payload, *, confirm=False, session=None):
    """Execute one operation inside an explicit caller transaction; never commit it."""
    if not db.in_transaction:
        raise ValueError("begin a sidecar transaction first")
    if type(source) not in (Native, Authority):
        raise TypeError("trusted source adapter required")
    if (
        op not in _FIELDS
        or not isinstance(payload, dict)
        or payload.keys() - set(_FIELDS[op].split())
    ):
        raise ValueError("invalid operation or fields")
    if op in _WRITES and confirm is not True:
        raise PermissionError("explicit confirmation required")
    db.execute("SAVEPOINT cognition_call")
    try:
        return public_result(op, _dispatch(db, source, op, payload, session))
    except BaseException as exc:
        db.execute("ROLLBACK TO cognition_call")
        if isinstance(exc, _Invalidated):
            # Roll back the requested operation first, then retire invalid
            # cached representations within the caller's outer transaction.
            try:
                _prune_tokens(db, exc.scope, exc.records)
            except BaseException:
                db.execute("ROLLBACK TO cognition_call")
                raise
        if isinstance(exc, (_Unavailable, AuthenticationError, AuthorityClientError)):
            return {"status": "unavailable"}
        raise
    finally:
        db.execute("RELEASE cognition_call")


def _cleanup_fresh_sidecar(target):
    for suffix in ("", "-journal", "-wal", "-shm"):
        artifact = Path(str(target / "cognition.db") + suffix)
        if artifact.exists():
            artifact.unlink()
    try:
        target.rmdir()
    except OSError:
        pass


def main(argv=None):
    import argparse
    from contextlib import closing
    import sys

    parser = argparse.ArgumentParser(
        description="Opt-in private working set. Supply a JSON object on stdin and PALIMPSEST_COGNITION_TOKEN in the environment.",
        allow_abbrev=False,
    )
    parser.add_argument("operation", choices=sorted(list(_FIELDS) + ["select"]))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--native", metavar="DB")
    source.add_argument("--authority", metavar="LOOPBACK_MCP_URL")
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--sidecar", metavar="PRIVATE_DIR")
    parser.add_argument(
        "--session",
        help="Operator-assigned session identifier for transition and prefetch",
    )
    parser.add_argument(
        "--confirm", action="store_true", help="Approve this one sidecar mutation"
    )
    parser.add_argument(
        "--hook",
        action="store_true",
        help="Use the bounded 500 ms no-retry, 2048-byte hook selection envelope",
    )
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("request too large")
        payload = json.loads(raw)
        token = os.environ["PALIMPSEST_COGNITION_TOKEN"]
        if args.native:
            store = Store(
                args.native,
                args.namespace,
                args.workspace,
                read_only=True,
                initialize=False,
            )
            adapter = Native(store, token)
        else:
            adapter = Authority(args.authority, args.namespace, args.workspace, token)
        if args.operation == "select":
            if args.sidecar or args.confirm:
                raise ValueError("select is read-only and takes no sidecar or confirmation")
            if not isinstance(payload, dict) or set(payload) != {"query", "budget"}:
                raise ValueError("select expects query and budget")
            result = adapter.select(
                payload["query"], payload["budget"], hook=args.hook
            )
            output = json.dumps(result, allow_nan=False)
        else:
            if args.hook:
                raise ValueError("hook mode is only available for select")
            if not args.sidecar:
                raise ValueError("--sidecar is required")
            selection_bind = (
                args.operation == "bind"
                and isinstance(payload, dict)
                and "selection" in payload
            )
            if selection_bind:
                if args.confirm is not True:
                    raise PermissionError("explicit confirmation required")
                validate_bind_selection(
                    adapter, payload.get("ids"), payload["selection"]
                )
            target = Path(args.sidecar)
            fresh = not target.exists()
            created_fresh = False
            try:
                with closing(sidecar(target)) as db, db:
                    created_fresh = fresh
                    db.execute("BEGIN IMMEDIATE")
                    result = run(
                        db,
                        adapter,
                        args.operation,
                        payload,
                        confirm=args.confirm,
                        session=args.session,
                    )
                    if selection_bind and "refs" not in result:
                        db.rollback()
                    output = json.dumps(result, allow_nan=False)
            except BaseException:
                if selection_bind and fresh:
                    _cleanup_fresh_sidecar(target)
                raise
            if selection_bind and created_fresh and "refs" not in result:
                _cleanup_fresh_sidecar(target)
    except Exception:
        # Authority failures, paths and rejected inputs may contain private data.
        print(
            "Cognition refused: check input, confirmation, credential, private directory and model configuration.",
            file=sys.stderr,
        )
        return 2
    print(output)
    return 1 if result.get("status") in ("unavailable", "error", "not_found") else 0


if __name__ == "__main__":
    raise SystemExit(main())