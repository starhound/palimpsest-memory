"""Bounded policy impact previews and reviewed process-local activation."""

import base64
import hashlib
import hmac
import json
import math
import secrets
import sqlite3

from contracts.operations import ContractError, IdempotencyConflict

from .freshness import FreshnessPolicy
from palimpsest.retrieval import support_decision
from palimpsest.domains.storage.security import CredentialRegistry

MAX_SQL_STEPS = 200000
MAX_RULES = 100
MAX_SELECTOR = 128
STATUSES = ("current", "review", "suppressed", "unknown", "unconfigured")


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _policy(config):
    try:
        if (
            not isinstance(config, dict)
            or len(config) > 2
            or set(config) - {"version", "rules"}
            or not isinstance(config.get("version"), str)
            or len(config["version"]) > MAX_SELECTOR
            or not isinstance(config.get("rules"), list)
            or len(config["rules"]) > MAX_RULES
        ):
            raise ValueError
        for rule in config["rules"]:
            if (
                not isinstance(rule, dict)
                or len(rule) > 4
                or set(rule)
                - {
                    "category",
                    "source_type",
                    "review_after_days",
                    "suppress_after_days",
                }
                or any(
                    key in rule and rule[key] is None
                    for key in ("review_after_days", "suppress_after_days")
                )
                or any(
                    not isinstance(rule.get(key, "*"), str)
                    or len(rule.get(key, "*")) > MAX_SELECTOR
                    for key in ("category", "source_type")
                )
            ):
                raise ValueError
        policy = FreshnessPolicy(config)
    except (ValueError, TypeError, OverflowError):
        raise ContractError("invalid or oversized freshness policy") from None
    return policy


def _config(policy):
    return {
        "version": policy.version,
        "rules": [
            {
                key: value
                for key, value in rule.items()
                if key != "specificity" and value is not None
            }
            for rule in policy.rules
        ],
    }


class FreshnessPolicyChanges:
    """Shares EngineSettings' lock/revision; receipts expire on process restart.

    Preview does not write even an audit row. Apply is separately authenticated,
    refuses incomplete/stale reviews, and changes this process only. It is not a
    persistent policy distribution system or a mutation retry interface.
    """

    def __init__(self, settings):
        self.settings = settings
        self.key = secrets.token_bytes(32)

    @property
    def store(self):
        return self.settings.service.store

    def _revision(self):
        current = _policy(_config(self.store.freshness_policy))
        return _digest([self.settings.epoch, self.settings.revision, _config(current)])

    def _actor(self, principal):
        return [
            getattr(principal, key)
            for key in (
                "principal_id",
                "credential_id",
                "agent",
                "deployment",
                "workspace",
            )
        ]

    def _sign(self, value):
        encoded = base64.urlsafe_b64encode(_canonical(value)).decode()
        signature = hmac.new(self.key, encoded.encode(), hashlib.sha256).hexdigest()
        return encoded + "." + signature

    def _decode(self, token):
        if (
            not isinstance(token, str)
            or not 1 <= len(token) <= 8192
            or not token.isascii()
        ):
            raise ContractError("a complete signed freshness review is required")
        encoded, separator, signature = token.partition(".")
        expected = hmac.new(self.key, encoded.encode(), hashlib.sha256).hexdigest()
        if not separator or not hmac.compare_digest(signature, expected):
            raise ContractError("invalid freshness review; preview again")
        try:
            return json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
        except (ValueError, UnicodeError):
            raise ContractError("invalid freshness review; preview again") from None

    def preview(self, principal, proposed_policy, scan_limit=500, as_of=None):
        CredentialRegistry.require(principal, "admin", self.store.workspace)
        with self.settings.lock, self.store.read_session():
            proposed = _policy(proposed_policy)
            report, receipt = self._compare(principal, proposed, scan_limit, as_of)
            report["review_token"] = self._sign(receipt) if report["complete"] else None
            return report

    def _compare(self, principal, proposed, scan_limit, as_of):
        if type(scan_limit) is not int or not 1 <= scan_limit <= 1000:
            raise ContractError("scan_limit must be an integer between 1 and 1000")
        current = _policy(_config(self.store.freshness_policy))
        revision = self._revision()
        scope, scope_args = self.store._candidate_scope_sql(principal)
        gates = self.store._candidate_policy_stages(
            "m.status='active'", self.store._temporal_eligibility_sql()
        )
        admitted = " AND ".join(f"(({expression}) IS TRUE)" for _, expression in gates)
        # No fact text, source locator, provenance payload or returned ID. Long
        # selectors cannot match either bounded policy; preserve wildcard behavior.
        # BLOB offsets preserve embedded NULs and UTF-8 bytes. TEXT length and
        # substr can silently stop at NUL and create a false selector match.
        raw_source = "CAST(m.source AS BLOB)"
        source_length = f"CASE instr({raw_source},x'3a') WHEN 0 THEN length({raw_source}) ELSE instr({raw_source},x'3a')-1 END"
        source = f"CASE WHEN ({source_length})<=512 THEN substr({raw_source},1,{source_length}) END"
        statement = f"""SELECT m.rowid AS row_number,
            CASE WHEN length(CAST(m.category AS BLOB))<=512 THEN m.category END AS category,
            {source} AS source,
            CASE WHEN length(CAST(m.created_at AS BLOB))<=128 THEN m.created_at END AS created_at,
            length(CAST(m.created_at AS BLOB))>128 AS oversized_timestamp,
            CASE WHEN length(CAST(m.vector_revision AS BLOB))<=128 THEN m.vector_revision END AS vector_revision,
            CASE WHEN length(CAST(m.support_score AS BLOB))<=128 THEN m.support_score END AS support_score,
            CASE WHEN m.provenance_complete IN ('1','true','TRUE') THEN 'true' ELSE 'false' END AS provenance_complete,
            CASE WHEN m.provenance_status IN ('legacy','verified','imported','superseded') THEN m.provenance_status ELSE 'unverifiable' END AS provenance_status,
            CASE WHEN m.stale_status IN ('current','revalidated','superseded') THEN m.stale_status ELSE 'unverifiable' END AS stale_status,
            CASE WHEN m.conflict_status IN ('unresolved','conflict','resolved_alternative') THEN m.conflict_status END AS conflict_status,
            coalesce(m.superseded_by,'')!='' AS has_successor, m.status
            FROM memories m WHERE {scope} AND {admitted} ORDER BY m.rowid LIMIT ?"""
        with self.store._connection() as db:
            instant = FreshnessPolicy._timestamp(
                as_of if as_of is not None else self.store._now(db)
            )
            if instant is None:
                raise ContractError("as_of must be a valid ISO 8601 timestamp")
            fixed = instant.isoformat()
            steps = 0

            def progress():
                nonlocal steps
                steps += 100
                return int(steps >= MAX_SQL_STEPS)

            db.set_progress_handler(progress, 100)
            try:
                rows = db.execute(
                    statement, [*scope_args, fixed, fixed, fixed, 0, scan_limit + 1]
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if str(exc) == "interrupted":
                    raise ContractError(
                        "freshness preview work limit exceeded; no counts available"
                    ) from None
                raise
            finally:
                db.set_progress_handler(None, 0)
        complete = len(rows) <= scan_limit
        selected = [dict(row) for row in rows[:scan_limit]]
        counts = [{status: 0 for status in STATUSES} for _ in range(2)]
        survivors = unknown = new_review = new_suppression = 0
        for row in selected:
            try:
                source_type = (
                    row["source"].decode("utf-8") if row["source"] is not None else ""
                )
            except UnicodeError:
                raise ContractError(
                    "invalid freshness preview policy metadata"
                ) from None
            row["source"] = source_type if len(source_type) <= MAX_SELECTOR else None
            if row["category"] is not None and len(row["category"]) > MAX_SELECTOR:
                row["category"] = None
            if (
                row["oversized_timestamp"]
                or row["vector_revision"] is None
                or row["support_score"] is None
            ):
                raise ContractError("freshness preview metadata exceeds bounds")
            row["superseded_by"] = "present" if row["has_successor"] else None
            try:
                if not math.isfinite(float(row["support_score"])):
                    raise ValueError
                supported = support_decision(
                    row,
                    threshold=self.store.support_threshold,
                    threshold_version=self.store.threshold_version,
                ).supported
            except (ValueError, TypeError, OverflowError):
                raise ContractError(
                    "invalid freshness preview policy metadata"
                ) from None
            if not supported:
                continue
            survivors += 1
            unknown += FreshnessPolicy._timestamp(row["created_at"]) is None
            before, after = (
                policy.assess(row, as_of=fixed) for policy in (current, proposed)
            )
            for counter, assessment in zip(counts, (before, after), strict=True):
                counter[assessment["freshness_status"]] += 1
            new_review += (
                after["freshness_review_required"]
                and not before["freshness_review_required"]
            )
            new_suppression += (
                after["freshness_suppressed"] and not before["freshness_suppressed"]
            )
        proposed_hash = _digest(_config(proposed))
        report = {
            "version": "freshness-impact-v1",
            "current_policy_revision": revision,
            "current_policy_version": current.version,
            "proposed_policy_version": proposed.version,
            "proposed_sha256": proposed_hash,
            "as_of": fixed,
            "scope": {
                "namespace": self.store.namespace,
                "workspace": self.store.workspace,
            },
            "population": "authorized-active-non-age-policy-survivors-not-query-replay",
            "scan_limit": scan_limit,
            "scoped_scanned": len(selected),
            "survivors": survivors,
            "unknown_timestamps": unknown,
            "current_counts": counts[0],
            "proposed_counts": counts[1],
            "new_review_required": new_review,
            "new_suppression": new_suppression,
            "complete": complete,
            "truncated": not complete,
            "counts_are_sample_only": not complete,
            "content_included": False,
            "dry_run": True,
            "persistence": "process-local; restart restores operator configuration",
        }
        receipt = {
            "revision": revision,
            "proposed_sha256": proposed_hash,
            "snapshot_sha256": _digest(selected),
            "as_of": fixed,
            "scan_limit": scan_limit,
            "scope": [self.store.namespace, self.store.workspace],
            "actor": self._actor(principal),
        }
        return report, receipt

    def apply(self, principal, proposed_policy, review_token):
        CredentialRegistry.require(principal, "admin", self.store.workspace)
        if self.store.read_only:
            raise PermissionError("freshness policy settings are read-only")
        if getattr(self.store._transaction_state, "connection", None) is not None:
            raise ContractError(
                "freshness policy requires an independent service transaction"
            )
        with self.settings.lock:
            proposed = _policy(proposed_policy)
            receipt = self._decode(review_token)
            if (
                receipt["revision"] != self._revision()
                or receipt["proposed_sha256"] != _digest(_config(proposed))
                or receipt["scope"] != [self.store.namespace, self.store.workspace]
                or receipt["actor"] != self._actor(principal)
            ):
                raise IdempotencyConflict(
                    "stale or mismatched freshness review; preview again"
                )
            previous = self.store.freshness_policy
            try:
                with self.store.transaction():
                    self.store.audit_event(
                        None,
                        json.dumps(self._actor(principal)),
                        "freshness_policy_apply",
                        "freshness_policy",
                        "ok",
                        details={
                            "previous_revision": receipt["revision"],
                            "proposed_sha256": receipt["proposed_sha256"],
                            "as_of": receipt["as_of"],
                            "persistence": "process-local",
                        },
                    )
                    report, current = self._compare(
                        principal, proposed, receipt["scan_limit"], receipt["as_of"]
                    )
                    if not report["complete"] or current != receipt:
                        raise IdempotencyConflict(
                            "freshness preview population changed; preview again"
                        )
            except BaseException:
                self.store.freshness_policy = previous
                raise
            # Publish only after audit commit succeeds. Concurrent readers must
            # never observe a proposal whose audit transaction later rolls back.
            self.store.freshness_policy = proposed
            self.settings.revision += 1
            return {
                "outcome": "applied",
                "policy_revision": self._revision(),
                "policy_version": proposed.version,
                "proposed_sha256": receipt["proposed_sha256"],
                "persistence": "process-local; restart restores operator configuration",
            }
