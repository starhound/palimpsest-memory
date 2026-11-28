"""Literal field comparisons of already-authorized stored revisions.

This is not linguistic entailment or a reconstructed historical metadata snapshot.
"""


def field_diff(before, after, *, retained=True):
    result = {
        "version": "correction-field-diff-v1",
        "basis": "current-stored-revisions",
        "status": "unavailable",
        "fields": {},
    }
    if not retained or any(
        row.get("status") not in {"active", "superseded"}
        or row.get("category")
        in {
            "secret",
            "prompt_injection",
            "do_not_remember",
            "deleted",
            "query_negative",
        }
        for row in (before, after)
    ):
        return result
    fields = {}
    old, new = before["content"], after["content"]
    if old != new:
        prefix = 0
        while prefix < min(len(old), len(new)) and old[prefix] == new[prefix]:
            prefix += 1
        suffix = 0
        while (
            suffix < min(len(old), len(new)) - prefix
            and old[len(old) - suffix - 1] == new[len(new) - suffix - 1]
        ):
            suffix += 1
        old_bytes = old[prefix : len(old) - suffix].encode("utf-8")
        new_bytes = new[prefix : len(new) - suffix].encode("utf-8")
        old_excerpt = old_bytes[:512].decode("utf-8", errors="ignore")
        new_excerpt = new_bytes[:512].decode("utf-8", errors="ignore")
        old_omitted = len(old_bytes) - len(old_excerpt.encode("utf-8"))
        new_omitted = len(new_bytes) - len(new_excerpt.encode("utf-8"))
        fields["content"] = {
            "old": old_excerpt,
            "new": new_excerpt,
            "old_omitted_bytes": old_omitted,
            "new_omitted_bytes": new_omitted,
            "prefix_chars": prefix,
            "suffix_chars": suffix,
            "truncated": bool(old_omitted or new_omitted),
        }
    for name in ("category", "visibility", "t_valid", "t_invalid"):
        if before.get(name) != after.get(name):
            change = {"old": before.get(name), "new": after.get(name)}
            omitted = {}
            for side in ("old", "new"):
                if isinstance(change[side], str):
                    raw = change[side].encode("utf-8")
                    change[side] = raw[:512].decode("utf-8", errors="ignore")
                    omitted[side + "_omitted_bytes"] = len(raw) - len(
                        change[side].encode("utf-8")
                    )
            if any(omitted.values()):
                change.update(omitted, truncated=True)
            fields[name] = change
    return {
        "version": "correction-field-diff-v1",
        "basis": "current-stored-revisions",
        "status": "available",
        "fields": fields,
    }
