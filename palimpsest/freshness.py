"""Configurable, non-mutating age assessments for durable memory retrieval."""

import math
from datetime import datetime, timezone


class FreshnessPolicy:
    """Evaluate age-based review/suppression rules without changing stored facts.

    Rules match the stored fact category and source type (the source prefix before
    the first colon). Age is only a policy signal; it never upgrades provenance or
    establishes that a claim is true.
    """

    DEFAULT_VERSION = "freshness-disabled-v1"

    def __init__(self, config=None):
        if config is None:
            config = {"version": self.DEFAULT_VERSION, "rules": []}
        if not isinstance(config, dict):
            raise ValueError("freshness_policy must be an object")
        version = config.get("version")
        rules = config.get("rules")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("freshness policy requires a non-empty version")
        if not isinstance(rules, list):
            raise ValueError("freshness policy rules must be a list")
        normalized = []
        for index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                raise ValueError(f"freshness rule {index} must be an object")
            category = rule.get("category", "*")
            source_type = rule.get("source_type", "*")
            if not isinstance(category, str) or not category or not isinstance(source_type, str) or not source_type:
                raise ValueError(f"freshness rule {index} selectors must be non-empty strings")
            review = rule.get("review_after_days")
            suppress = rule.get("suppress_after_days")
            for name, value in (("review_after_days", review), ("suppress_after_days", suppress)):
                if value is None:
                    continue
                try:
                    valid = (
                        isinstance(value, (int, float))
                        and not isinstance(value, bool)
                        and value >= 0
                        and math.isfinite(value)
                    )
                except OverflowError:
                    # Oversized Python integers cannot be represented by the
                    # floating-point age arithmetic used by this policy.
                    valid = False
                if not valid:
                    raise ValueError(f"{name} must be a finite non-negative number")
            if review is None and suppress is None:
                raise ValueError(f"freshness rule {index} requires a review or suppression threshold")
            if review is not None and suppress is not None and suppress < review:
                raise ValueError("suppress_after_days must not precede review_after_days")
            normalized.append({"category": category, "source_type": source_type,
                               "review_after_days": review, "suppress_after_days": suppress,
                               "specificity": int(category != "*") + int(source_type != "*")})
        self.version = version
        self.rules = tuple(normalized)

    def preview(self):
        """Inspect selector pairs without reading records or changing selection.

        Indexes refer to the original, zero-based declaration order. Overlap is
        a pairwise configuration warning: a more specific third rule may win
        for that intersection. Partial reports must not be treated as clean.
        """
        diagnostics = []
        checked = 0
        total = len(self.rules) * (len(self.rules) - 1) // 2
        comparison_limit, diagnostic_limit = 10000, 100
        for left_index, left in enumerate(self.rules):
            for right_index in range(left_index + 1, len(self.rules)):
                if checked >= comparison_limit or len(diagnostics) >= diagnostic_limit:
                    break
                right = self.rules[right_index]
                checked += 1
                if left["specificity"] != right["specificity"]:
                    continue
                selectors = ("category", "source_type")
                if not all(left[key] == right[key] or "*" in (left[key], right[key])
                           for key in selectors):
                    continue
                identical = all(left[key] == right[key] for key in selectors)
                diagnostic = {
                    "kind": "identical_selectors" if identical else "equal_specificity_overlap",
                    "rule_indexes": [left_index, right_index],
                    "preferred_rule_index": left_index,
                }
                if identical:
                    diagnostic["shadowed_rule_index"] = right_index
                diagnostics.append(diagnostic)
            if checked >= comparison_limit or len(diagnostics) >= diagnostic_limit:
                break
        return {
            "preview_version": "freshness-preview-v1",
            "policy_version": self.version,
            "tie_semantics": "first-declared-most-specific",
            "rule_index_base": 0,
            "rule_count": len(self.rules),
            "diagnostics": diagnostics,
            "checked_pairs": checked,
            "total_pairs": total,
            "comparison_limit": comparison_limit,
            "diagnostic_limit": diagnostic_limit,
            "complete": checked == total,
        }

    @staticmethod
    def _timestamp(value):
        if not isinstance(value, str) or not value:
            return None
        try:
            # Python 3.10 lacks compact-offset support in fromisoformat.
            # Normalize only a terminal HHMM offset on a timestamp, leaving
            # malformed values to the standard parser's existing refusal.
            text = value.replace("Z", "+00:00")
            if len(text) >= 16 and text[-5:-4] in {"+", "-"} and text[-4:].isascii() and text[-4:].isdigit():
                text = text[:-2] + ":" + text[-2:]
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None

    def assess(self, record, as_of=None):
        source = str(record.get("source") or "")
        source_type = source.split(":", 1)[0]
        matching = [rule for rule in self.rules
                    if rule["category"] in ("*", record.get("category"))
                    and rule["source_type"] in ("*", source_type)]
        if not matching:
            return {"freshness_policy_version": self.version,
                    "freshness_source_type": source_type,
                    "freshness_status": "unconfigured",
                    "freshness_age_days": None,
                    "freshness_review_required": False,
                    "freshness_suppressed": False}
        rule = max(matching, key=lambda item: item["specificity"])
        created = self._timestamp(record.get("created_at"))
        reference = self._timestamp(as_of) if as_of is not None else datetime.now(timezone.utc)
        age = None if created is None or reference is None else max(0.0, (reference - created).total_seconds() / 86400.0)
        review = rule["review_after_days"]
        suppress = rule["suppress_after_days"]
        if age is None:
            status, review_required, suppressed = "unknown", False, False
        elif suppress is not None and age >= suppress:
            status, review_required, suppressed = "suppressed", bool(review is not None and age >= review), True
        elif review is not None and age >= review:
            status, review_required, suppressed = "review", True, False
        else:
            status, review_required, suppressed = "current", False, False
        return {"freshness_policy_version": self.version,
                "freshness_source_type": source_type,
                "freshness_status": status,
                "freshness_age_days": None if age is None else round(age, 6),
                "freshness_review_required": review_required,
                "freshness_suppressed": suppressed}

    def apply(self, records, as_of=None):
        visible = []
        for original in records:
            item = dict(original)
            item.update(self.assess(item, as_of=as_of))
            if not item["freshness_suppressed"]:
                visible.append(item)
        return visible
