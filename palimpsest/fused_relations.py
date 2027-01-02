"""Conservative two-hop composition from affirmative, independently anchored evidence."""

from __future__ import annotations

import re

from .retrieval import query_support_tokens

# Query operators, grammatical carriers, and weak relation words do not count as
# record-specific anchors. This is domain-independent rather than a question list.
_QUERY_STOP = frozenset(
    "a an the is are was were be being been of to for by with on in at from and or that which who what where when it its their his her this these those under does do did can could should would will please tell show find identify read trace join connect relate pair determine together according as into about".split()
)
_NEGATIVE = re.compile(
    r"\b(?:not|never|no|without|except|unless|if|cannot|might|may|formerly|previously|uncertain|unconfirmed)\b|n['’]t\b|\?",
    re.I,
)
# Broad relation predicates; require affirmative relational evidence on both
# sides rather than treating any token overlap as a fact.
_RELATION = re.compile(
    r"\b(?:authoriz\w*|locat\w*|giv\w*|connect\w*|nam\w*|record\w*|cover\w*|find\w*|assign\w*|link\w*|specif\w*|identif\w*|mention\w*|associat\w*|request\w*|describ\w*|mark\w*|tie\w*|support\w*|operat\w*|fund\w*|require\w*|need\w*|store\w*|manag\w*|administer\w*|stock\w*|suppl\w*|provid\w*|sell\w*|house\w*|install\w*|control\w*|coordinat\w*|contain\w*|hold\w*|place\w*|transfer\w*|move\w*|use\w*|own\w*|belong\w*|carry\w*|include\w*|list\w*|state\w*|show\w*|indicate\w*|work\w*|live\w*|review\w*|lead\w*|repair\w*|inspect\w*|deliver\w*|calibrat\w*|maintain\w*)\b",
    re.I,
)
_REF = re.compile(
    r"\b(?:ref(?:erence)?|key|case|id)\s*[:#-]?\s*([A-Z]{1,5}\d[\w-]*|\d{1,6})\b", re.I
)


def _terms(text: str) -> set[str]:
    result = set()
    for token in query_support_tokens(text):
        token = token.casefold()
        if token in _QUERY_STOP:
            continue
        # Normalize common inflections without domain-specific query templates.
        irregular = {
            "found": "find",
            "finds": "find",
            "shown": "show",
            "given": "give",
            "written": "write",
        }
        if token in irregular:
            token = irregular[token]
        elif token in {"authorization", "authorizations"}:
            token = "authorize"
        elif token in {"location", "locations"}:
            token = "locate"
        elif token.endswith("assignment"):
            token = token[:-9] + "assign"
        elif token.endswith("ization") and len(token) > 8:
            token = token[:-7] + "ize"
        elif token.endswith("ation") and len(token) > 6:
            token = token[:-5] + "ate"
        elif token.endswith("ies") and len(token) > 4:
            token = token[:-3] + "y"
        elif token.endswith("ing") and len(token) > 5:
            token = token[:-3]
        elif token.endswith("ed") and len(token) > 4:
            token = token[:-2]
            if token.endswith(("r", "t", "g")):
                token += "e"
            elif token.endswith("i"):
                token = token[:-1] + "y"
        elif token.endswith("s") and len(token) > 3:
            token = token[:-1]
        result.add(token)
    return result


def _phrases(clause, query_terms):
    # Keep bridge words adjacent and retain proper names. A predicate repeated
    # on both sides is not an independent linking phrase.
    words = re.findall(r"[\w-]+", clause.casefold())
    # A single proper name may be the only shared spelling of an intermediate.
    for word in clause.split():
        clean = word.strip(".,:;!?()[]{}\"'")
        if clean[:1].isupper() and clean.casefold() not in _QUERY_STOP | query_terms:
            yield (clean.casefold(),)
    phrase = []
    for word in [*words, ""]:
        if word and word not in _QUERY_STOP and not _RELATION.fullmatch(word):
            phrase.append(word)
            continue
        if 2 <= len(phrase) <= 8 and set(phrase) - query_terms:
            yield tuple(phrase)
        phrase.clear()


def _title_request(query):
    return re.fullmatch(
        r"what (?:is|was) (?:the )?(.+?) (?:selection|choice|pick) (?:called|named|titled)\??",
        query.strip(),
        re.I,
    )


def missing_endpoint(query, content):
    """A lone intermediate must not be treated as an answer to a second relation."""
    title = _title_request(query)
    if title:
        return not any(
            _terms(title[1]) <= _terms(clause)
            and re.search(r"\b(?:is|was) (?:called|named|titled) \w+", clause, re.I)
            and not _NEGATIVE.search(clause)
            for clause in re.split(r"[.!?;\n]", content)
        )
    if not re.match(r"\s*(?:who|where|which)\b", query, re.I):
        return False
    predicates = _RELATION.findall(query.casefold())
    if len(predicates) < 2:
        return False
    where = query.strip().casefold().startswith("where ")
    endpoint = predicates[-1 if where else 0]
    if endpoint.endswith(("er", "or")) or not _terms(endpoint):
        return False
    return _terms(endpoint).isdisjoint(_terms(content))


def _selection_title(query, rows):
    """Bind a selection's object to the grammatical subject of a naming clause."""
    request = _title_request(query)
    if not request:
        return None
    anchors = _terms(request[1])
    if len(anchors) < 2:
        return []
    choices = []
    titles = []
    for row in rows:
        if (
            not row.get("candidate_sources")
            or not row.get("lane_status")
            or row.get("eligible") is False
        ):
            continue
        content = row.get("content", "")
        if len(content) > 4096 or _NEGATIVE.search(content):
            continue
        for clause in re.split(r"[.!?;:\n]", content.casefold())[:16]:
            clause = " ".join(clause.split())
            choice = re.search(
                r"\b(?:voted for|chose|selected|picked) (?:the |a |an )?([\w-]+(?: [\w-]+){0,4}?)(?: as (?:its|their|the) (.+))?$",
                clause,
            )
            if (
                choice
                and anchors <= _terms(clause)
                and not re.search(r"\b(?:or|and|if|unless)\b", clause)
            ):
                choices.append((row, choice[1]))
            title = re.fullmatch(
                r"(?:the )?([\w-]+(?: [\w-]+){0,4}) (?:is|was) (?:titled|named|called) (.+)",
                clause,
            )
            if title and not re.search(
                r"\b(?:or|and|unknown|pending|unavailable)\b", title[2]
            ):
                titles.append((row, title[1]))
    if len(choices) != 1:
        return []
    left, obj = choices[0]
    matches = [row for row, subject in titles if subject in {obj, obj.split()[-1]}]
    return (
        [left, matches[0]]
        if len(matches) == 1 and matches[0]["id"] != left["id"]
        else []
    )


def _link_clauses(rows):
    for row in rows:
        text = row.get("content", "")
        if (
            not row.get("candidate_sources")
            or not row.get("lane_status")
            or row.get("eligible") is False
            or len(text) > 4096
            or _NEGATIVE.search(text)
        ):
            continue
        refs = frozenset(ref.casefold() for ref in _REF.findall(text))
        for clause in re.split(r"[!;:\n]|\.(?!\d)", text)[:16]:
            clause = " ".join(clause.split())
            yield row, clause, refs


def selected_container_pair(query, rows):
    """An unqualified packing statement needs one unambiguous selected object."""
    request = re.fullmatch(
        r"(?:what|which) container (?:held|contained) the ([\w-]+(?: [\w-]+){0,3}) "
        r"(?:chosen|picked|selected) for the ([\w-]+(?: [\w-]+){0,5})\??",
        " ".join(query.casefold().split()),
    )
    if not request:
        return None
    obj, event = request.groups()
    first = re.compile(
        rf"\b(?:selected|chose|picked) the ((?:[\w-]+ ){{0,3}}{re.escape(obj)}) for the (.+)$",
        re.I,
    )
    second = re.compile(
        rf"the ((?:[\w-]+ ){{0,3}}{re.escape(obj)}) was (?:packed|stored|placed|sealed) (?:in|inside) (?:a|an|the) [\w-]+(?: [\w-]+){{0,4}}",
        re.I,
    )

    def event_key(value):
        return re.sub(r"\b(?:display|exhibit)$", "exhibition", value.casefold())

    choices, containers = [], []
    for row, clause, refs in _link_clauses(rows):
        if re.search(
            r"\b(?:and|or|unknown|pending|unavailable|unidentified|either)\b",
            clause,
            re.I,
        ):
            continue
        chosen = first.search(clause)
        if chosen:
            choices.append((row, chosen[1].casefold(), refs, event_key(chosen[2])))
        packed = second.fullmatch(clause)
        if packed:
            containers.append((row, packed[1].casefold(), refs))
    selected = [choice for choice in choices if choice[3] == event_key(event)]
    if len(selected) != 1:
        return []
    source, name, refs, _ = selected[0]
    matches = [
        row
        for row, item, labels in containers
        if labels == refs and (item == name or (item == obj and len(choices) == 1))
    ]
    if len(matches) != 1 or matches[0]["id"] == source["id"]:
        return []
    return [source, matches[0]]


def measurement_pair(query, rows):
    """Resolve a named object before measuring its offset from a fixed landmark."""
    request = re.fullmatch(
        r"how far (upstream|downstream|above|below) is the ([a-z]+(?:[- ][a-z]+){0,4}) ([a-z]+) from the ([a-z]+(?: [a-z]+){0,3})\??",
        " ".join(query.casefold().split()),
    )
    if not request:
        return None
    direction, context, kind, landmark = request.groups()
    context = context.replace("-", " ")
    if landmark == "path":
        landmark = "(?:foot)?path"
    first = re.compile(
        rf"\b(?:selected|chose|picked) (?:the )?{kind} ([\w-]+) for the {context}$",
        re.I,
    )
    second = re.compile(
        rf"(?:the )?{kind} ([\w-]+) (?:stands|is|lies|sits) \d+(?:\.\d+)? "
        rf"(?:met(?:er|re)s?|kilomet(?:er|re)s?|feet|foot|miles?|yards?|km|m|ft) {direction} from the {landmark}$",
        re.I,
    )
    sources, targets = [], []
    for row, clause, refs in _link_clauses(rows):
        for pattern, bucket in ((first, sources), (second, targets)):
            match = (
                pattern.search(clause)
                if pattern is first
                else pattern.fullmatch(clause)
            )
            if match:
                bucket.append((row, match[1].casefold(), refs))
    if len(sources) != 1:
        return []
    source, name, refs = sources[0]
    matches = [row for row, key, labels in targets if key == name and labels == refs]
    return (
        [source, matches[0]]
        if len(matches) == 1 and matches[0]["id"] != source["id"]
        else []
    )


def retrieve_two_hop(query: str, fused_rows, *, max_rows: int = 128):
    """Select one unambiguous pair from the actual ranked, scoped candidates."""
    if (
        not isinstance(query, str)
        or not 0 < len(query) <= 4096
        or not 1 <= max_rows <= 128
    ):
        return []
    if len(fused_rows) > max_rows or _NEGATIVE.search(query.strip().rstrip("?")):
        return []
    selection = _selection_title(query, fused_rows)
    if selection is not None:
        return selection
    qterms = _terms(query)
    if len(qterms) < 3:
        return []
    names = {
        word.casefold() for word in re.findall(r"(?<!^)\b[A-Z][\w-]+", query.strip())
    }
    constraints = (names & qterms) | qterms.intersection(
        {
            "price",
            "cost",
            "budget",
            "deadline",
            "author",
            "weight",
            "temperature",
            "color",
            "material",
            "serial",
            "code",
            "quantity",
            "signed",
            "owner",
        }
    )
    # Never pair a labelled record through weaker incidental prose. Index each
    # assertion by its full reference set, or by its contiguous bridge phrases.
    index = {}
    count = 0
    matches = {}
    predicates = _RELATION.findall(query.lower())
    roles = [
        word[:-2]
        for word in predicates
        if word.endswith(("er", "or")) and word != "deliver"
    ]
    verbs = [word for word in predicates if word[:-2] not in roles]
    where = query.lower().startswith("where ")
    endpoint = _terms(verbs[-1 if where else 0]) if verbs else set()
    for row in fused_rows:
        if (
            not row.get("candidate_sources")
            or not row.get("lane_status")
            or row.get("eligible") is False
        ):
            continue
        content = row.get("content", "")
        if not content or len(content) > 4096 or _NEGATIVE.search(content):
            continue
        clauses = re.split(r"[.!?;\n]|\b(?:but|whereas|however)\b", content, flags=re.I)
        for clause in clauses[:16]:
            if not _RELATION.search(clause):
                continue
            terms = _terms(clause)
            anchors = terms & qterms
            if not anchors:
                continue
            refs = frozenset(value.casefold() for value in _REF.findall(clause))
            if not refs and _REF.search(content):
                continue
            keys = [refs] if refs else _phrases(clause, qterms)
            for key in keys:
                count += 1
                if count > 512:
                    return []
                bucket = index.setdefault(key, [])
                current = (row, anchors, terms, clause)
                for prior in bucket:
                    other = prior[1]
                    if (
                        prior[0]["id"] == row["id"]
                        or not constraints <= anchors | other
                    ):
                        continue
                    if not anchors - other or not other - anchors:
                        continue
                    if refs or len(key) > 1:
                        # Labelled or full-phrase joins need independent evidence
                        # on both records, even when a relation verb is omitted.
                        if min(len(anchors), len(other)) >= 2:
                            matches[frozenset((prior[0]["id"], row["id"]))] = (
                                prior[0],
                                row,
                            )
                        continue
                    for source, target in ((prior, current), (current, prior)):
                        if len(source[1]) < 2 or not target[1] & endpoint:
                            continue
                        if not target[2] - qterms - set(key):
                            continue
                        if any(
                            not any(term.startswith(role) for term in source[2])
                            for role in roles
                        ):
                            continue
                        if where and not re.search(
                            r"\b(?:at|in|near|inside|beside)\s+\w+", target[3], re.I
                        ):
                            continue
                        matches[frozenset((source[0]["id"], target[0]["id"]))] = (
                            source[0],
                            target[0],
                        )
                    if len(matches) > 1:
                        return []
                bucket.append(current)
    return list(next(iter(matches.values()))) if len(matches) == 1 else []


_CHAIN_LABEL = r"[\w-]+(?: [\w-]+){0,7}"
_CHAIN_DENIAL = re.compile(
    r"\b(?:and|or|but|might|could|would|should|allegedly|reportedly|possibly|"
    r"claims?|claimed|says?|said|suggests?|suggested|speculates?|speculated|"
    r"proposes?|proposed|suspected|probably|instead|perhaps|"
    r"formerly|previously|unknown|unverified|planned|only|pending|whether)\b"
)
_SCHEDULE = re.compile(
    rf"(?:when|what time) does (?:the )?({_CHAIN_LABEL}) for (?:the )?({_CHAIN_LABEL}) (open|close|start|end)"
)
_CLOCK = (
    r"(?:dawn|dusk|sunrise|sunset|midday|noon|midnight|"
    r"(?:1[0-2]|0?[1-9])(?::[0-5]\d)? ?[ap]m|(?:[01]?\d|2[0-3]):[0-5]\d)"
)


def _nested_request(query):
    # X acts on Y required by Z managed by A. Reversing any edge changes
    # the answer, even if both records have the same bag of words.
    if not query.startswith("which ") or query.count(" by ") != 2:
        return None
    outer, middle, owner = query[6:].split(" by ")
    pairs = list(_RELATION.finditer(outer))
    if len(pairs) != 2 or " " not in middle:
        return None
    action, need = pairs
    resource, manage = middle.rsplit(" ", 1)
    if not _RELATION.fullmatch(manage) or need.end() != len(outer):
        return None
    labels = (
        owner.removeprefix("the "),
        resource.removeprefix("the "),
        outer[action.end():need.start()].strip().removeprefix("the "),
        outer[:action.start()].strip(),
    )
    verbs = (manage, need[0], action[0])
    if not all(re.fullmatch(_CHAIN_LABEL, label) for label in labels):
        return None
    if not (manage.endswith("ed") and need[0].endswith("ed") and action[0].endswith("s")):
        return None
    return labels, verbs


def _nested_link(text, step, anchor, labels, verbs):
    matches = [m for m in _RELATION.finditer(text) if _terms(m[0]) == _terms(verbs[step])]
    if len(matches) != 1 or not matches[0][0].endswith("s"):
        return None
    verb = matches[0]
    subject = text[:verb.start()].strip().removeprefix("the ")
    obj = text[verb.end():].strip().removeprefix("the ")
    if not all(re.fullmatch(_CHAIN_LABEL, side) for side in (subject, obj)):
        return None
    if step == 2:
        # The outer assertion names the requested actor, not its object.
        return subject if obj == anchor and subject.endswith(" " + labels[3]) else None
    if subject != anchor or obj == labels[step + 1]:
        return None
    if f" {labels[step + 1]} " in f" {obj} ":
        return obj
    return None


def _schedule_link(text, step, anchor, request):
    place, activity, event = request.groups()
    label = re.escape(anchor)
    if step == 0:
        # The entire assigned subject must match, including project qualifiers.
        match = re.fullmatch(
            rf"(?:(?:{_CHAIN_LABEL} )?(?:assigned|routed|directed|allocated) (?:the )?{label}"
            rf"|(?:the )?{label} (?:is|are|was|were) (?:assigned|routed|directed|allocated))"
            rf" to (?:the )?({_CHAIN_LABEL})", text,
        )
        return match[1] if match else None
    if step == 1:
        match = re.fullmatch(
            rf"(?:the )?{label} (?:accepts|receives|processes|handles) (?:the )?({_CHAIN_LABEL}) "
            rf"at (?:the )?({_CHAIN_LABEL})", text,
        )
        # A generic type can resolve to a named point. Once the query
        # supplies a qualifier, it names the whole point, not a suffix.
        if not match:
            return None
        named = match[2] == place if " " in place else match[2].endswith(" " + place)
        if not named:
            return None
        # A passenger counter is not a freight counter at the same facility.
        kinds = {activity, activity.split()[-1]}
        if kinds & {"deliveries", "shipments", "freight", "cargo", "parcels"}:
            kinds.update({"freight", "cargo"})
        return match[2] if match[1] in kinds else None
    match = re.fullmatch(rf"(?:the )?{label} {event}s at ({_CLOCK})", text)
    return match[1] if match else None


_DEPENDENT_QUESTION = re.compile(
    rf"why (?:was|did) (?:the )?({_CHAIN_LABEL}) (fail|[\w-]+ed),? and "
    r"what (fixed|restored|repaired|resolved|corrected|restarted) it[?.]?"
)
_UNCONFIRMED_LINK = re.compile(
    r"\b(?:almost|nearly|possible|unlikely|unclear|undetermined|unspecified|undisclosed|"
    r"unexplained|mystery|rumou?rs?|rumou?red|supposedly|apparently|alleged|reported|"
    r"thinks?|thought|believes?|believed|denies|denied|doubts?|doubted|hypothetical|"
    r"tbd|unproven|failed to|tried to|seemed to)\b"
)


def cause_remedy_request(query):
    """Identify dependent requests before a generic two-record join can claim them."""
    return _DEPENDENT_QUESTION.fullmatch(" ".join(query.casefold().split()))


def cause_remedy_evidence(request, selected, contradiction_candidates=None):
    """Require explicit cause and remedy assertions with no matching denial."""
    subject, action, remedy = request.groups()
    if action == "fail":
        action = "failed"
    # Either the whole subject precedes the predicate, or the subject
    # includes the actor and object on opposite sides of an active verb.
    subjects = [rf"(?:the )?{re.escape(subject)} (?:was )?{action}"]
    denial_subjects = [
        rf"(?:the )?{re.escape(subject)} (?:was not|wasn['\u2019]t) {action}",
        rf"(?:the )?{re.escape(subject)} (?:was )?{action},? not",
    ]
    if action == "failed":
        # In an active denial, the auxiliary carries the past tense.
        denial_subjects.append(
            rf"(?:the )?{re.escape(subject)} (?:(?:did not|didn['\u2019]t) fail|never failed)"
        )
    words = subject.split()
    for split in range(1, len(words)):
        actor, obj = " ".join(words[:split]), " ".join(words[split:])
        subjects.append(
            rf"(?:the )?{re.escape(actor)} {action} (?:the )?{re.escape(obj)}"
        )
        denial_subjects.append(
            rf"(?:the )?{re.escape(actor)} {action} (?:the )?{re.escape(obj)},? not"
        )
    causal = r"(?:because(?: of)?|due to|owing to)"
    cause = re.compile(rf"(?:{'|'.join(subjects)}) {causal} (.+)")
    denied_cause = re.compile(rf"(?:{'|'.join(denial_subjects)}) {causal} (.+)")
    not_because = re.compile(rf"(?:(?:{'|'.join(subjects)}),? not) {causal} (.+)")
    fix = re.compile(rf"({_CHAIN_LABEL}) {remedy} (?:the )?{re.escape(subject)}")
    remedy_forms = "|".join(re.escape(value) for value in {remedy, *_terms(remedy)})
    denied_fix = re.compile(
        rf"({_CHAIN_LABEL}) (?:never|did not|didn['\u2019]t|does not|doesn['\u2019]t|"
        rf"was not|wasn['\u2019]t) (?:{remedy_forms}) (?:the )?{re.escape(subject)}"
    )
    split_remedy = re.compile(
        rf",?\s+and\s+(?=(?:{_CHAIN_LABEL}) {re.escape(remedy)}\b)"
    )

    def usable(row):
        if not isinstance(row, dict) or row.get("eligible") is False:
            return False
        if not row.get("candidate_sources") or not isinstance(
            row.get("lane_status"), dict
        ):
            return False
        return any(
            row["lane_status"].get(lane) in {"available", "scored"}
            for lane in row["candidate_sources"]
        )

    def assertions(row):
        text = row.get("content", "")
        if not isinstance(text, str) or len(text) > 4096:
            return
        for sentence in re.split(r"[.!;\n]", text.casefold()):
            normalized = " ".join(sentence.split())
            for coordinated in re.split(r"\bbut\b", normalized):
                for clause in split_remedy.split(coordinated):
                    clause = " ".join(clause.split())
                    if clause and len(clause) <= 512:
                        yield clause

    def cause_key(text):
        terms = []
        for token in query_support_tokens(text):
            token = token.casefold()
            if token in _QUERY_STOP | {"cause", "reason"}:
                continue
            if token in {"failure", "failures"}:
                token = "fail"
            normalized = _terms(token)
            if normalized:
                terms.append(next(iter(normalized)))
        return tuple(terms)

    reasons, remedies, denials, remedy_denials = {}, {}, set(), set()
    candidates = (
        selected if contradiction_candidates is None else contradiction_candidates
    )
    if not isinstance(candidates, (list, tuple)) or len(candidates) > 128:
        return []
    for row in candidates:
        if not usable(row):
            continue
        for clause in assertions(row):
            if _CHAIN_DENIAL.search(clause) or _UNCONFIRMED_LINK.search(clause):
                continue
            if match := denied_fix.fullmatch(clause):
                remedy_denials.add(match[1])
            match = denied_cause.fullmatch(clause) or not_because.fullmatch(clause)
            if match and not _NEGATIVE.search(match[1]):
                terms = cause_key(match[1])
                if terms:
                    denials.add(terms)
    for row in selected:
        if not usable(row):
            continue
        for clause in assertions(row):
            if (
                _NEGATIVE.search(clause)
                or _CHAIN_DENIAL.search(clause)
                or _UNCONFIRMED_LINK.search(clause)
            ):
                continue
            if match := cause.fullmatch(clause):
                terms = cause_key(match[1])
                if terms:
                    reasons[row["id"], terms] = row
            if match := fix.fullmatch(clause):
                if _terms(match[1]):
                    remedies[row["id"], match[1]] = row
    if len(reasons) != 1 or len(remedies) != 1:
        return []
    reason_key, cause_row = next(iter(reasons.items()))
    if reason_key[1] in denials:
        return []
    remedy_key, fix_row = next(iter(remedies.items()))
    if remedy_key[1] in remedy_denials:
        return []
    return [cause_row] if cause_row["id"] == fix_row["id"] else [cause_row, fix_row]


_STORAGE_REQUEST = re.compile(
    rf"where (is|are) (?:the )?({_CHAIN_LABEL}) for (?:the )?({_CHAIN_LABEL}) (stored|kept)"
)
_NEGATED_ACTION = re.compile(r"\b(?:does not|doesn['’]t) ([\w-]+)\b")
_NEGATED_STATE = re.compile(r"\b(is|are|was|were) not\b|\b(is|are|was|were)n['’]t\b")


def _present_action(match):
    action = match[1]
    return action[:-1] + "ies" if action.endswith("y") else action + "s"


_EXCLUSIVE_STORAGE = re.compile(
    r"\b(is|are) (?:only (stored|kept)|(stored|kept) only) (?=(?:at|in|inside|near|beside|on) )"
)
_COMPOUND = re.compile(r",? (?:and|but) ")
_AUXILIARY = r"(?:is|are|was|were|does)(?:n['’]t)?"
_CONTINUED_PREDICATE = re.compile(rf"(?:{_AUXILIARY}|never|no longer) ")
_SUBJECT_BOUNDARY = re.compile(rf"\b(?:{_AUXILIARY}|works?|operates?|never|no longer)\b")


def _denied_links(text):
    """Extract vetoes only: splitting a compound cannot create a positive witness."""
    if not _NEGATIVE.search(text):
        return
    parts = _COMPOUND.split(text, maxsplit=4)
    subject = None
    for clause in parts:
        # Only a veto can inherit the immediately preceding subject. A new
        # explicit subject replaces it; never infer a positive link this way.
        predicate = clause.removeprefix("it ")
        if subject and _CONTINUED_PREDICATE.match(predicate):
            clause = f"{subject} {predicate}"
        else:
            verb = _SUBJECT_BOUNDARY.search(clause) or _RELATION.search(clause)
            subject = clause[:verb.start()].strip() if verb else None
        if not _NEGATIVE.search(clause) or _CHAIN_DENIAL.search(clause) or _UNCONFIRMED_LINK.search(clause):
            continue
        normalized = _NEGATED_ACTION.sub(_present_action, clause)
        normalized = _NEGATED_STATE.sub(lambda m: m[1] or m[2], normalized)
        normalized = re.sub(r"\b(?:never|no longer) ", "", normalized)
        if not _NEGATIVE.search(normalized):
            yield normalized


def _chain_assertions(fused, active, check_time, *, storage=False):
    """Keep denials for conflict checks only, never as affirmative witnesses."""
    if not isinstance(fused, (list, tuple)) or len(fused) > 128:
        return None
    seen = {}
    rows = []
    for row in fused:
        if check_time:
            check_time()
        if not isinstance(row, dict) or row.get("eligible") is False:
            continue
        ident, content = row.get("id"), row.get("content")
        if not isinstance(ident, str) or not ident or not row.get("revision"):
            continue
        if not isinstance(content, str) or len(content) > 4096:
            continue
        if not any(lane in active and row.get("lane_status", {}).get(lane) in {"available", "scored"}
                   for lane in row.get("candidate_sources", ())):
            continue
        text = " ".join(content.casefold().split()).removesuffix(".")
        if ident in seen:
            if seen[ident] != row:
                return None
            continue
        seen[ident] = row
        if _NEGATIVE.search(text):
            rows.extend((link, row, True) for link in _denied_links(text))
            continue
        if storage:
            # Keep the original row for dense admission and exact readback.
            # Ignore only a location qualifier, not an arbitrary restriction.
            text = _EXCLUSIVE_STORAGE.sub(lambda m: f"{m[1]} {m[2] or m[3]} ", text)
        if not _CHAIN_DENIAL.search(text) and not _UNCONFIRMED_LINK.search(text):
            rows.append((text, row, False))
    return rows


def storage_evidence(query, fused, active, *, check_time):
    """Resolve a scoped requirement before using a shared item's location.

    None delegates unrelated requests. A one-row direct answer still needs
    normal dense admission. Never fall back to a loose join on an item name.
    """
    question = " ".join(query.casefold().split()).rstrip("?.")
    request = _STORAGE_REQUEST.fullmatch(question)
    if not request:
        return None
    verb, kind, owner, action = request.groups()
    rows = _chain_assertions(fused, active, check_time, storage=True)
    if not rows:
        return []
    needs = re.compile(
        rf"(?:the )?{re.escape(owner)} (?:requires?|needs?|uses?) (?:the |an? )?({_CHAIN_LABEL})"
    )
    choices, denied_items = [], set()
    for text, row, denied in rows:
        check_time()
        need = needs.fullmatch(text)
        if not need or f" {kind} " not in f" {need[1]} ":
            continue
        if denied:
            denied_items.add(need[1])
        else:
            choices.append((need[1], row))
    if len(choices) > 1:
        return []
    item, source = choices[0] if choices else (None, None)
    if item in denied_items or item == kind:
        return []
    scope = rf"for (?:the )?{re.escape(owner)}"
    direct = rf"(?:the )?{re.escape(kind)} {scope}"
    subject = direct if item is None else rf"(?:{direct}|(?:the )?{re.escape(item)})"
    # Keep the project separate from the place name: a loose noun phrase
    # would absorb e.g. "at the other site" as another cabinet modifier.
    word = r"(?!(?:for|at|on|in|of|by|under|inside|near|beside|from|with|to|according|until|unless|when|after|before|since)\b)[\w-]+"
    location = re.compile(
        rf"(?:{scope}, )?({subject}) {verb} {action} "
        rf"(at|in|inside|near|beside|on) (?:the |an? )?({word}(?: {word}){{0,7}})(?: {scope})?"
    )
    destinations, denials = [], set()
    for text, row, denied in rows:
        check_time()
        found = location.fullmatch(text)
        if not found:
            continue
        key = ("in" if found[2] == "inside" else found[2], found[3])
        if denied:
            denials.add(key)
        else:
            destinations.append((found[1], row, key))
    if len(destinations) != 1:
        return []
    subject_text, destination, key = destinations[0]
    if key in denials:
        return []
    if re.fullmatch(direct, subject_text):
        return [destination]
    return [source, destination] if source and source["id"] != destination["id"] else []


def three_hop_evidence(query, fused, active, *, check_time=None):
    """Follow three directed assertions in the eligible pool, without new reads.

    None delegates unrelated questions. A recognized question with a missing,
    conflicting or cyclic edge must abstain instead of leaking a partial chain.
    """
    if not isinstance(query, str) or len(query) > 4096 or not set(active) & {"lexical", "dense", "entity", "bsc"}:
        return None
    question = " ".join(query.casefold().split()).rstrip("?.")
    schedule = _SCHEDULE.fullmatch(question)
    nested = _nested_request(question) if not schedule else None
    if not schedule and not nested:
        return None
    rows = _chain_assertions(fused, active, check_time)
    if not rows:
        return []
    anchor = schedule[2] if schedule else nested[0][0]
    seen = {anchor}

    if schedule:
        # A direct assertion has no missing joins. Preserve normal one-row
        # admission, including its existing dense threshold and slot checks.
        direct = re.compile(
            rf"(?:the )?{re.escape(schedule[1])} for (?:the )?{re.escape(anchor)} {schedule[3]}s at {_CLOCK}"
        )
        if any(direct.fullmatch(text) and not denied for text, _, denied in rows):
            return None

    chain = []
    for step in range(3):
        witness = None
        denied_links = set()
        for text, row, denied in rows:
            if check_time:
                check_time()
            link = (_schedule_link(text, step, anchor, schedule) if schedule
                    else _nested_link(text, step, anchor, *nested))
            if link is None:
                continue
            if denied:
                denied_links.add(link)
                continue
            if witness is not None or link in seen or row in chain:
                return []
            witness = (link, row)
        if witness is None or witness[0] in denied_links:
            return []
        anchor, fact = witness
        seen.add(anchor)
        chain.append(fact)
    return chain
