"""Palimpsest deterministic merge protocol (MELD-style).

Merges facts from a source export into a target store within the SAME
namespace/workspace (export_facts pulls from a store's list_facts(), which is
already namespace/workspace scoped). Pure deterministic logic only: no LLM
calls, no network, stdlib only.

Fact contract (dicts): id, content, source, category, t_valid (ISO 8601
string), entities (list[str]), status ('active'/'superseded'/'deleted'),
chain_root.

Public API
----------
export_facts(store) -> list[dict]
    All active facts from a store, via store.list_facts().
plan_merge(target_facts, source_facts, jaccard_threshold=0.5) -> dict
    Deterministic merge plan with keys: add, supersede, reverse_supersede,
    conflicts, duplicates, links.
apply_plan(store, plan) -> dict
    Execute the plan (remember() for adds, store.correct(target_id, content,
    source) for supersedes; conflicts and reverse_supersedes apply nothing)
    and return a summary dict of counts.

Counterpart rule: two facts are counterparts iff entity-set Jaccard >=
jaccard_threshold AND content-token Jaccard >= 0.4. Resolution: newer
t_valid wins (ISO 8601 string comparison; a missing t_valid counts as
oldest). Equal t_valid, or bidirectional contradiction (a source fact
newer than one counterpart but older than another), is flagged as a
conflict and NEVER auto-resolved. Exact content+entity duplicates are
skipped as 'duplicates' and never re-added.
"""
import re

_CONTENT_JACCARD = 0.4

_PLAN_KEYS = ("add", "supersede", "reverse_supersede", "conflicts", "duplicates", "links")


def _tokens(text):
    """Token set for content comparison."""
    return set(re.findall(r"\w+", (text or "").lower()))


def _entity_set(fact):
    """Normalized (lowercased, blank-stripped) entity set of a fact."""
    return {str(e).strip().lower() for e in (fact.get("entities") or []) if str(e).strip()}


def _jaccard(a, b, empty_equal):
    if not a and not b:
        return 1.0 if empty_equal else 0.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _entity_jaccard(source_fact, target_fact):
    # Two entity-less facts count as entity-identical; the content gate still applies.
    return _jaccard(_entity_set(source_fact), _entity_set(target_fact), empty_equal=True)


def _content_jaccard(source_fact, target_fact):
    return _jaccard(_tokens(source_fact.get("content")), _tokens(target_fact.get("content")), empty_equal=False)


def _is_duplicate(source_fact, target_fact):
    """Exact content + entity duplicate (entity order/case ignored)."""
    return ((source_fact.get("content") or "") == (target_fact.get("content") or "")
            and _entity_set(source_fact) == _entity_set(target_fact))


def _is_counterpart(source_fact, target_fact, jaccard_threshold):
    if _entity_jaccard(source_fact, target_fact) < jaccard_threshold:
        return False
    return _content_jaccard(source_fact, target_fact) >= _CONTENT_JACCARD


def _similarity(source_fact, target_fact):
    return _entity_jaccard(source_fact, target_fact) + _content_jaccard(source_fact, target_fact)


def _t_valid(fact):
    return fact.get("t_valid") or ""


def export_facts(store):
    """All active facts from a store (same namespace/workspace), via store.list_facts()."""
    return list(store.list_facts())


from palimpsest.originals import localize_conflict  # conflict diagnosis (best-effort)


def _diagnosis(source_fact, target_fact):
    """Best-effort differential-unbinding diagnosis of a conflicting pair (see originals.py).
    Failure of the holographic layer degrades to no extra keys, never an error."""
    try:
        d = localize_conflict(source_fact.get("content", ""), target_fact.get("content", ""))
        return {"diagnosis": {"verdict": d["verdict"],
                              "agreeing_roles": [r["role"] for r in d["agreeing_roles"]],
                              "disagreeing_roles": [r["role"] for r in d["disagreeing_roles"]]}}
    except Exception:
        return {}


def plan_merge(target_facts, source_facts, jaccard_threshold=0.5):
    """Build a deterministic merge plan of source_facts into target_facts.

    Returns a dict with keys:
      add              -- source facts with no counterpart (to be remembered)
      supersede        -- [{'target_id', 'reason', 'new_fact'}] where the
                          source fact is newer and wins
      reverse_supersede-- [{'target_id', 'source_id', 'reason'}] where the
                          target is newer; the source fact must NOT be added
      conflicts        -- flagged ties / bidirectional contradictions; never
                          auto-resolved (entries carry target_id, reason,
                          source_fact and target_fact for manual review)
      duplicates       -- exact content+entity matches; skipped
      links            -- typed links {'type': 'supersedes'|'same_entity'|
                          'contradicts', 'from': id, 'to': id}
    """
    plan = {key: [] for key in _PLAN_KEYS}
    consumed = set()  # target ids already resolved by an earlier source fact

    for source_fact in source_facts:
        # 1) Exact content+entity duplicates: skipped, never re-added.
        duplicate = next((tf for tf in target_facts if _is_duplicate(source_fact, tf)), None)
        if duplicate is not None:
            plan["duplicates"].append({"source_id": source_fact.get("id"),
                                       "target_id": duplicate.get("id")})
            if source_fact.get("id") and duplicate.get("id"):
                plan["links"].append({"type": "same_entity", "from": source_fact["id"],
                                      "to": duplicate["id"]})
            continue

        # 2) Counterparts: entity Jaccard >= threshold AND content Jaccard >= 0.4.
        counterparts = [tf for tf in target_facts
                        if tf.get("id") not in consumed
                        and _is_counterpart(source_fact, tf, jaccard_threshold)]
        if not counterparts:
            plan["add"].append(source_fact)
            continue

        # Deterministic best counterpart: highest combined similarity, then id.
        best = sorted(counterparts,
                       key=lambda tf: (-_similarity(source_fact, tf), str(tf.get("id"))))[0]
        best_id = best.get("id")
        has_ids = bool(source_fact.get("id") and best_id)

        source_newer = _t_valid(source_fact) > _t_valid(best)
        best_newer = _t_valid(best) > _t_valid(source_fact)

        if not source_newer and not best_newer:
            # t_valid tie: flagged, never auto-resolved.
            consumed.add(best_id)
            plan["conflicts"].append({
                "target_id": best_id,
                "reason": f"t_valid tie at {_t_valid(source_fact)!r}; manual resolution required",
                "source_fact": source_fact,
                "target_fact": best,
                **_diagnosis(source_fact, best),
            })
            if has_ids:
                plan["links"].append({"type": "contradicts", "from": source_fact["id"],
                                      "to": best_id})
        elif source_newer and not all(_t_valid(source_fact) > _t_valid(tf) for tf in counterparts):
            # Bidirectional contradiction: source beats the best counterpart but
            # loses to (or ties) another. Flagged, never auto-resolved.
            for tf in counterparts:
                consumed.add(tf.get("id"))
            plan["conflicts"].append({
                "target_id": best_id,
                "reason": "bidirectional contradiction: source is newer than some counterparts "
                          "and older than (or tied with) others; manual resolution required",
                "source_fact": source_fact,
                "target_fact": best,
                **_diagnosis(source_fact, best),
            })
            if has_ids:
                plan["links"].append({"type": "contradicts", "from": source_fact["id"],
                                      "to": best_id})
        elif best_newer and not all(_t_valid(tf) > _t_valid(source_fact) for tf in counterparts):
            # Mirror image: best counterpart is newer but source beats another.
            for tf in counterparts:
                consumed.add(tf.get("id"))
            plan["conflicts"].append({
                "target_id": best_id,
                "reason": "bidirectional contradiction: target is newer than the closest "
                          "counterpart but source is newer than another; manual resolution required",
                "source_fact": source_fact,
                "target_fact": best,
                **_diagnosis(source_fact, best),
            })
            if has_ids:
                plan["links"].append({"type": "contradicts", "from": source_fact["id"],
                                      "to": best_id})
        elif source_newer:
            # Uniform: source is newer than every counterpart. Source wins.
            consumed.add(best_id)
            plan["supersede"].append({
                "target_id": best_id,
                "reason": f"source t_valid {_t_valid(source_fact)!r} newer than target "
                          f"t_valid {_t_valid(best)!r}",
                "new_fact": source_fact,
            })
            if has_ids:
                plan["links"].append({"type": "supersedes", "from": source_fact["id"],
                                      "to": best_id})
        else:
            # Uniform: every counterpart is newer. Target wins; source not added.
            consumed.add(best_id)
            plan["reverse_supersede"].append({
                "target_id": best_id,
                "source_id": source_fact.get("id"),
                "reason": f"target t_valid {_t_valid(best)!r} newer than source t_valid "
                          f"{_t_valid(source_fact)!r}; source fact not added",
            })
            if has_ids:
                plan["links"].append({"type": "supersedes", "from": best_id,
                                      "to": source_fact["id"]})

    return plan


def apply_plan(store, plan):
    """Execute a merge plan against a store.

    Adds go through store.remember(...); supersedes through
    store.correct(target_id, new_fact content, source). Reverse supersedes,
    conflicts and duplicates intentionally apply NOTHING. Returns a summary
    dict of counts (plus 'errors' listing any store-level failures).
    """
    summary = {
        "added": 0,
        "superseded": 0,
        "reverse_superseded": 0,
        "conflicts": 0,
        "duplicates": 0,
        "links": 0,
        "errors": [],
    }

    for fact in plan.get("add", []):
        try:
            store.remember(
                fact.get("content"),
                fact.get("source") or "merge",
                category=fact.get("category") or "general",
                t_valid=fact.get("t_valid"),
                entities=fact.get("entities"),
            )
            summary["added"] += 1
        except Exception as exc:  # store-level failure; keep merging the rest
            summary["errors"].append({"op": "add", "id": fact.get("id"), "error": str(exc)})

    for entry in plan.get("supersede", []):
        new_fact = entry.get("new_fact") or {}
        try:
            store.correct(
                entry.get("target_id"),
                new_fact.get("content"),
                new_fact.get("source") or "merge",
                t_valid=new_fact.get("t_valid"),
            )
            summary["superseded"] += 1
        except Exception as exc:
            summary["errors"].append({"op": "supersede", "id": entry.get("target_id"),
                                      "error": str(exc)})

    # Never applied; counted so callers can report what was deliberately skipped.
    summary["reverse_superseded"] = len(plan.get("reverse_supersede", []))
    summary["conflicts"] = len(plan.get("conflicts", []))
    summary["duplicates"] = len(plan.get("duplicates", []))
    summary["links"] = len(plan.get("links", []))
    return summary
