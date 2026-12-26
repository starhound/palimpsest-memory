"""Scoped maintenance of remote OpenSearch authorities for a multi-profile Hermes deployment.

One operator process drives the lifecycle ``Engine`` for every configured profile. Each
profile is its own scope: its own authority endpoint, namespace, workspace, credentials
and private state directory. Nothing is shared between profiles and nothing is enrolled
by default:

* Working sets exist only after an operator-confirmed ``bind``; ticks never create one.
* Review of captured candidates is **evaluation only** unless a profile's policy names
  ``approve_unique`` / ``consolidate_duplicates`` *and* ``personal_owner``; those switches
  are separate and each needs the operator's write credential.
* Authority credentials are read from environment variables *named* in the deployment
  file; the file, the status output and every report hold no secret, endpoint or content.
* A remote authority stamps an un-dated record with its own write instant, which is not
  an event time, so time-ordered derivations (timeline, episodes, transitions, prefetch)
  are refused for remote scopes; only evidence-pinned ``practice`` derivation runs.

Candidate capture happens in the remote authority (the Hermes plugin writes through MCP),
so there is no in-process hook to observe it. Each tick instead walks the authority's own
pending queue with a durable per-scope cursor and a review ledger in the private state, so
a restart resumes where it stopped and an unchanged candidate is not re-reviewed until the
ledger entry ages out. A decision is written to a local intent record before any remote
change, so an interrupted commit is finished (never repeated) on the next tick.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from palimpsest.authority_client import AuthorityClient, AuthorityClientError, _endpoint
from palimpsest.cognition import Authority
from palimpsest.domains.cognition.engine_lifecycle import (
    Engine,
    MaintenancePolicy,
    SQLiteWorkingSets,
    State,
    WorkingSetConflict,
    open_private_db,
)
from palimpsest.domains.cognition.materialization import Materializer
from palimpsest.domains.review.candidate_adjudication import (
    PersonalPolicy,
    match_content,
    recommend,
)
from palimpsest.opensearch_candidates import promotion_request_id

DEPLOYMENT_VERSION = "cognition-remote-maintenance-v1"
ADJUDICATION_VERSION = "remote-candidate-adjudication-v1"
MAX_SCOPES = 32
DEFAULT_REVIEW_TTL_S = 86400
_PROFILE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}\Z")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")
_TOP_KEYS = {"version", "scopes"}
_SCOPE_KEYS = {"profile", "endpoint", "namespace", "workspace", "read_token_env",
               "write_token_env", "policy", "review_ttl_s"}
# Remote records carry no trustworthy event time, so these derivations stay off.
_TIME_FEATURES = ("timeline", "episodes", "transitions", "prefetch")


class DeploymentError(ValueError):
    """The deployment file is unsafe or inconsistent. Messages never echo its content."""


class ProtectedReviewHold(Exception):
    """The authority runs protected review; maintenance reviews and commits nothing there."""


class ScopeUnavailable(Exception):
    """A profile cannot run; ``reason`` is a fixed, content-free code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


# --------------------------------------------------------------------------------------
# Deployment file
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ScopeConfig:
    profile: str
    endpoint: str
    namespace: str
    workspace: str
    read_token_env: str
    write_token_env: str | None = None
    policy: MaintenancePolicy | None = None
    review_ttl_s: int = DEFAULT_REVIEW_TTL_S

    @property
    def identity(self) -> str:
        """Stable, secret-free identity pinned into the profile's private state."""
        return _digest("remote-scope-v1", self.endpoint, self.namespace, self.workspace)

    @property
    def label(self) -> str:
        return self.identity[:16]


def _scope_from(raw: object) -> ScopeConfig:
    if not isinstance(raw, dict) or not raw.keys() <= _SCOPE_KEYS:
        raise DeploymentError("invalid scope entry")
    for key in ("profile", "endpoint", "namespace", "workspace", "read_token_env"):
        if not isinstance(raw.get(key), str):
            raise DeploymentError("invalid scope entry")
    if not _PROFILE.fullmatch(raw["profile"]):
        raise DeploymentError("invalid profile name")
    try:
        endpoint = _endpoint(raw["endpoint"])
        # Same bounds the authority client applies; reject before any process starts.
        AuthorityClient(endpoint, raw["namespace"], raw["workspace"], "x" * 32)
    except (AuthorityClientError, ValueError):
        raise DeploymentError("invalid authority endpoint or scope") from None
    names = [raw["read_token_env"]]
    write_env = raw.get("write_token_env")
    if write_env is not None:
        if not isinstance(write_env, str):
            raise DeploymentError("invalid scope entry")
        names.append(write_env)
    if any(not _ENV_NAME.fullmatch(name) for name in names) or len(set(names)) != len(names):
        raise DeploymentError("credential variable names must be valid and distinct")
    ttl = raw.get("review_ttl_s", DEFAULT_REVIEW_TTL_S)
    if type(ttl) is not int or not 60 <= ttl <= 30 * 86400:
        raise DeploymentError("invalid review_ttl_s")
    policy = None
    if raw.get("policy") is not None:
        try:
            policy = MaintenancePolicy.from_mapping(raw["policy"])
        except ValueError:
            raise DeploymentError("invalid maintenance policy") from None
        if any(getattr(policy, name) for name in _TIME_FEATURES):
            raise DeploymentError("remote scopes expose no stored event time; timeline, episodes, "
                                  "transitions and prefetch are refused")
        if policy.adjudicate and write_env is None:
            raise DeploymentError("candidate review needs the operator's write credential variable")
    return ScopeConfig(raw["profile"], endpoint, raw["namespace"], raw["workspace"], raw["read_token_env"],
                       write_env, policy, ttl)


def parse_deployment(raw: object) -> list[ScopeConfig]:
    if not isinstance(raw, dict) or not raw.keys() <= _TOP_KEYS or raw.get("version") != DEPLOYMENT_VERSION:
        raise DeploymentError("invalid deployment file")
    scopes_raw = raw.get("scopes")
    if not isinstance(scopes_raw, list) or not 1 <= len(scopes_raw) <= MAX_SCOPES:
        raise DeploymentError("invalid scope list")
    scopes = [_scope_from(item) for item in scopes_raw]
    for key, message in (
            (lambda s: s.profile, "duplicate profile"),
            (lambda s: (s.namespace, s.workspace), "two profiles share one namespace and workspace"),
            (lambda s: s.read_token_env, "two profiles share one credential variable")):
        keys = [key(s) for s in scopes]
        if len(set(keys)) != len(keys):
            raise DeploymentError(message)
    write_names = [s.write_token_env for s in scopes if s.write_token_env]
    if len(set(write_names)) != len(write_names) or set(write_names) & {s.read_token_env for s in scopes}:
        raise DeploymentError("two profiles share one credential variable")
    return scopes


def load_deployment(path: str | os.PathLike) -> list[ScopeConfig]:
    """Read an operator-owned private regular JSON file; refuse anything else."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > 65536):
            raise DeploymentError("private deployment file required")
        raw = os.read(fd, 65537)
    finally:
        os.close(fd)
    try:
        return parse_deployment(json.loads(raw))
    except json.JSONDecodeError:
        raise DeploymentError("invalid deployment file") from None


# --------------------------------------------------------------------------------------
# Remote candidate review (evaluation always; commit only under an explicit policy)
# --------------------------------------------------------------------------------------
class _RemoteQueue:
    """The slice of a candidate service the engine needs: a bounded, cursored listing."""

    def __init__(self, client: AuthorityClient):
        self._client = client

    def list(self, state: str, limit: int, after: str | None = None) -> dict[str, Any]:
        if self._client.health(write=True).get("protected_review") is not False:
            # The queue belongs to independent reviewers; the maintenance credential never reads it.
            raise ProtectedReviewHold("protected review")
        return self._client.candidate_list(state=state, limit=limit, after=after)


class RemoteAdjudicator:
    """``CandidateAdjudicator`` over the authority's MCP tools and the operator write credential.

    Evaluation is read-only. A decision is recorded in the private local state *before* the
    remote call and completed after it, so a crash replays the same deterministic request
    ids instead of deciding twice. The authority performs the commit with its own
    embedding at write time, which is why the vector is computed at commit and never
    supplied from here; the receipt it returns is checked and kept.
    """

    def __init__(self, client: AuthorityClient, state: State, *, scan_limit: int | None = None,
                 cache_s: float = 30.0, monotonic=time.monotonic):
        if scan_limit is not None and (type(scan_limit) is not int or scan_limit < 1):
            raise ValueError("scan_limit must be a positive integer or None")
        self.client, self.state, self.scan_limit = client, state, scan_limit
        self.service = _RemoteQueue(client)
        self._cache_s, self._monotonic = cache_s, monotonic

    # -- evidence ---------------------------------------------------------------------------
    def _protected(self) -> bool:
        return self.client.health(write=True).get("protected_review") is not False

    def _inspect(self, candidate_id: str) -> dict[str, Any]:
        row = self.client.candidate_inspect(candidate_id)
        content, provenance = row.get("content"), row.get("provenance")
        if (row.get("id") != candidate_id or not isinstance(content, str)
                or hashlib.sha256(content.encode()).hexdigest() != row.get("confirmation_sha256")
                or type(row.get("revision")) is not int or not isinstance(row.get("status"), str)):
            raise AuthorityClientError("invalid candidate readback")
        valid = (isinstance(provenance, dict) and isinstance(provenance.get("owner_actor"), str)
                 and isinstance(provenance.get("created_at"), str)
                 and type(provenance.get("turn_verified")) is bool)
        return {**row, "provenance": provenance if valid else None}

    def _scan_peers(self, content: str, own_created: Any, own_id: str):
        """Stream peer pages and retain only exact-match witnesses, never a peer corpus."""
        from palimpsest.domains.review.candidate_adjudication import _conflicts, _signature

        duplicate = None
        conflict = None
        inspected = 0
        truncated = False
        mine = _signature(content)
        for state in ("pending", "approved"):
            cursor = None
            while True:
                page = self.client.candidate_list(state=state, limit=50, after=cursor)
                items = page.get("candidates")
                next_after = page.get("next_after")
                if (not isinstance(items, list) or "next_after" not in page
                        or (next_after is not None and not isinstance(next_after, str))):
                    raise AuthorityClientError("incomplete candidate page")
                previous = cursor
                previous_item = cursor
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                        raise AuthorityClientError("invalid candidate page row")
                    ident = item["id"]
                    if previous_item is not None and ident <= previous_item:
                        raise AuthorityClientError("candidate IDs did not increase")
                    previous_item = ident
                    if (item.get("status") != state or type(item.get("revision")) is not int
                            or not isinstance(item.get("confirmation_sha256"), str)):
                        raise AuthorityClientError("invalid candidate page evidence")
                    if self.scan_limit is not None and inspected >= self.scan_limit:
                        truncated = True
                        break
                    row = self._inspect(ident)
                    if (row["status"] != state or row["revision"] != item["revision"]
                            or row["confirmation_sha256"] != item["confirmation_sha256"]):
                        raise AuthorityClientError("candidate page evidence changed")
                    inspected += 1
                    if row["provenance"] is None:
                        raise AuthorityClientError("candidate peer provenance is invalid")
                    if ident != own_id:
                        if mine is not None and _signature(row["content"]) == mine:
                            created = (row["provenance"]["created_at"], ident)
                            witness = {"kind": "candidate", "id": ident, "canonical": created < own_created}
                            if duplicate is None or (witness["canonical"] and not duplicate["canonical"]) or (witness["canonical"] == duplicate["canonical"] and ident < duplicate["id"]):
                                duplicate = witness
                        elif conflict is None and _conflicts(content, row["content"]):
                            conflict = {"kind": "candidate", "id": ident}
                if truncated:
                    break
                if next_after is None:
                    break
                if (not isinstance(next_after, str) or (previous is not None and next_after <= previous)
                        or (items and next_after != items[-1]["id"])):
                    raise AuthorityClientError("candidate cursor did not match checked page")
                cursor = next_after
            if truncated:
                break
        return ([duplicate] if duplicate else [], [conflict] if conflict else [], inspected, truncated)

    def _scan_memories(self, content: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, bool]:
        """Page memories and retain bounded exact duplicate/conflict witnesses."""
        from palimpsest.domains.review.candidate_adjudication import _conflicts, _signature

        duplicate = None
        conflict = None
        seen = 0
        offset: int | None = 0
        mine = _signature(content)
        while offset is not None:
            page = self.client.browse(limit=25, offset=offset)
            rows = page.get("results")
            next_offset = page.get("next_offset")
            if (not isinstance(rows, list) or "next_offset" not in page
                    or type(next_offset) not in (int, type(None))
                    or (next_offset is not None and (next_offset != offset + len(rows) or not rows))):
                raise AuthorityClientError("incomplete authority browse")
            if self.scan_limit is not None and seen + len(rows) > self.scan_limit:
                rows = rows[:max(0, self.scan_limit - seen)]
                truncated = True
            else:
                truncated = False
            for memory in rows:
                if (not isinstance(memory, dict) or not isinstance(memory.get("id"), str)
                        or not isinstance(memory.get("content"), str)):
                    raise AuthorityClientError("invalid authority browse row")
                seen += 1
                if mine is not None and _signature(memory["content"]) == mine:
                    if duplicate is None or memory["id"] < duplicate["id"]:
                        duplicate = {"kind": "memory", "id": memory["id"], "canonical": True}
                elif conflict is None and _conflicts(content, memory["content"]):
                    conflict = {"kind": "memory", "id": memory["id"]}
            if truncated:
                return ([duplicate] if duplicate else [], [conflict] if conflict else [], seen, True)
            offset = next_offset
        return ([duplicate] if duplicate else [], [conflict] if conflict else [], seen, False)

    def _scans(self, content: str, own_created: Any, own_id: str):
        peers = self._scan_peers(content, own_created, own_id)
        memories = self._scan_memories(content)
        return peers, memories

    def evaluate(self, candidate_id: str) -> dict[str, Any]:
        """Read-only report over exact matching. Never writes and needs no policy."""
        if self._protected():
            # Protected review belongs to independent human reviewers; nothing here reads or
            # decides a protected candidate, and the maintenance credential has no part in it.
            return {"version": ADJUDICATION_VERSION, "candidate_id": candidate_id, "provenance": None,
                    "duplicates": [], "conflicts": [], "similarity_used": False,
                    "protected_review": True, "recommendation": "protected_review"}
        row = self._inspect(candidate_id)
        report: dict[str, Any] = {
            "version": ADJUDICATION_VERSION, "candidate_id": candidate_id, "revision": row["revision"],
            "provenance": row["provenance"], "duplicates": [], "conflicts": [], "similarity_used": False,
            "content_sha256": row["confirmation_sha256"], "protected_review": False}
        if row["status"] != "pending":
            report["recommendation"] = "already_decided"
            return report
        if row["provenance"] is None:
            report["recommendation"] = "provenance_invalid"
            return report
        from palimpsest.redaction import redact
        if len(row["content"]) > 512 or redact(row["content"])[1]:
            report["recommendation"] = "manual_check"
            return report
        own_created = (row["provenance"]["created_at"], candidate_id)
        (peer_duplicates, peer_conflicts, candidate_count, peers_truncated), \
            (memory_duplicates, memory_conflicts, memory_count, memories_truncated) = self._scans(
                row["content"], own_created, candidate_id)
        report["duplicates"] = peer_duplicates + memory_duplicates
        report["conflicts"] = peer_conflicts + memory_conflicts
        truncated = peers_truncated or memories_truncated
        report["scan"] = {"candidates": candidate_count, "memories": memory_count, "truncated": truncated}
        report.update(recommend(row["provenance"]["turn_verified"], report["duplicates"],
                                report["conflicts"], truncated))
        return report

    # -- commit -----------------------------------------------------------------------------
    def adjudicate(self, candidate_id: str, policy: PersonalPolicy | None) -> dict[str, Any]:
        if not isinstance(policy, PersonalPolicy):
            raise PermissionError("explicit personal adjudication policy required")
        intent = self.state.intent(candidate_id)
        if intent is not None:
            return self._finish(candidate_id, intent, policy)
        report = self.evaluate(candidate_id)
        recommendation = report["recommendation"]
        base = {"status": "held", "candidate_id": candidate_id, "recommendation": recommendation}
        if recommendation == "protected_review":
            return {**base, "reason": "protected_review"}
        provenance = report.get("provenance")
        if not isinstance(provenance, dict) or provenance["owner_actor"] != policy.personal_owner:
            return {**base, "reason": "owner_not_covered_by_policy"}
        if recommendation == "unique" and policy.approve_unique:
            action, target = "approve", None
        elif (recommendation in ("duplicate_of_memory", "duplicate_of_candidate")
              and policy.consolidate_duplicates):
            action, target = "reject_duplicate", report["duplicate_of"]
        else:
            return {**base, "reason": "no_authorized_action"}
        intent = self.state.write_intent(candidate_id, report["revision"], action, policy.digest,
                                         report["content_sha256"], target)
        return self._finish(candidate_id, intent, policy)

    def _expected_memory_id(self, candidate_id: str) -> str:
        from palimpsest.opensearch_authority import _digest as authority_digest

        return authority_digest(self.client.namespace, self.client.workspace,
                                promotion_request_id(candidate_id))

    def _finish(self, candidate_id: str, intent: dict[str, Any], policy: PersonalPolicy) -> dict[str, Any]:
        if intent["policy_digest"] != policy.digest:
            return {"status": "conflict", "candidate_id": candidate_id,
                    "reason": "adjudicated_under_different_policy"}
        if intent["outcome"] is not None:
            return {"status": "adjudicated", "candidate_id": candidate_id, "replayed": True,
                    "recommendation": json.loads(intent["outcome"]).get("decision")}
        if self._protected():
            return {"status": "held", "candidate_id": candidate_id, "reason": "protected_review"}
        try:
            if intent["action"] == "approve":
                result = self.client.candidate_approve(
                    candidate_id, intent["content_sha256"], request_id=f"adjudicate-approve:{candidate_id}")
                expected = self._expected_memory_id(candidate_id)
                if (result.get("status") != "approved" or result.get("authority_status") != "active"
                        or result.get("authority_memory_id") != expected):
                    raise AuthorityClientError("promotion readback did not match the request")
                receipt = result.get("vector_receipt")
                proven = (isinstance(receipt, dict) and receipt.get("computed_at_commit") is True
                          and isinstance(receipt.get("vector_sha256"), str)
                          and _SHA.fullmatch(receipt["vector_sha256"]) is not None)
                outcome = {"decision": "approved", "authority_memory_id": expected,
                           "authority_revision": result.get("authority_revision"),
                           "vector": ({k: receipt[k] for k in ("model", "dimension", "vector_sha256",
                                                               "computed_at_commit")
                                       if k in receipt} if proven else None)}
            else:
                result = self.client.candidate_reject(candidate_id,
                                                     request_id=f"adjudicate-reject:{candidate_id}")
                if result.get("status") != "rejected":
                    raise AuthorityClientError("rejection readback did not match the request")
                outcome = {"decision": "rejected_duplicate", "duplicate_of": intent["target"]}
        except AuthorityClientError:
            try:
                self.client.health(write=True)
            except AuthorityClientError:
                raise  # an outage proves nothing; the intent stays open and is replayed
            # The authority answered and refused (revoked or paused consent, candidate already
            # decided, protected claim, denied credential). Nothing was committed here.
            return {"status": "held", "candidate_id": candidate_id, "reason": "refused_by_authority"}
        self._scan = None
        self.state.finish_intent(candidate_id, outcome)
        return {"status": "adjudicated", "candidate_id": candidate_id, "replayed": False,
                "recommendation": outcome["decision"],
                "vector_unverified": outcome.get("vector") is None and outcome["decision"] == "approved"}


# --------------------------------------------------------------------------------------
# Per-profile runtime
# --------------------------------------------------------------------------------------
def _private_dir(path: Path) -> Path:
    path = Path(path).absolute()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise PermissionError("private directory required")
    return path


class ScopeRuntime:
    """One profile's engine, built from its own credentials and its own private state."""

    def __init__(self, config: ScopeConfig, state_root: Path, env: dict[str, str] | None = None, *,
                 clock=time.time):
        self.config, self.clock = config, clock
        self.env = os.environ if env is None else env
        self.state_dir = state_root / config.profile
        self.state: State | None = None
        self.engine: Engine | None = None
        self.adjudicator: RemoteAdjudicator | None = None

    def open(self) -> ScopeRuntime:
        cfg = self.config
        read = self.env.get(cfg.read_token_env)
        write = self.env.get(cfg.write_token_env) if cfg.write_token_env else None
        if not read:
            raise ScopeUnavailable("credential_missing")
        try:
            _private_dir(self.state_dir.parent)
            self.state = State(open_private_db(self.state_dir))
        except (OSError, PermissionError):
            raise ScopeUnavailable("state_unavailable") from None
        try:
            if not self.state.bind_identity(cfg.identity):
                raise ScopeUnavailable("state_scope_mismatch")
            try:
                source = Authority(cfg.endpoint, cfg.namespace, cfg.workspace, read, exact_bridge=True)
                adjudicator = None
                if write:
                    adjudicator = RemoteAdjudicator(
                        AuthorityClient(cfg.endpoint, cfg.namespace, cfg.workspace, read, write), self.state)
            except (AuthorityClientError, ValueError):
                raise ScopeUnavailable("credential_invalid") from None
            self.adjudicator = adjudicator
            self.engine = Engine(source, SQLiteWorkingSets(self.state), self.state, policy=cfg.policy,
                                 adjudicator=adjudicator, clock=self.clock,
                                 materializer=Materializer(self.state_dir), review_ttl_s=cfg.review_ttl_s)
        except BaseException:
            self.close()
            raise
        return self

    def close(self) -> None:
        if self.state is not None:
            self.state.close()
            self.state = None

    def __enter__(self) -> ScopeRuntime:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()


def _tally(items: list[dict[str, Any]], key: str = "status") -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        value = str(item.get(key))
        out[value] = out.get(value, 0) + 1
    return out


def sanitize_tick(report: dict[str, Any]) -> dict[str, Any]:
    """Counts by outcome only: no set names, candidate ids, digests of content or text."""
    out: dict[str, Any] = {"status": report.get("status")}
    if "recheck_status" in report:
        out["recheck_status"] = report["recheck_status"]
    adjudicate = [{"status": "held", "reason": "protected_review"}
                  if r.get("status") == "error:ProtectedReviewHold" else r
                  for r in report.get("adjudicate", [])]
    if "adjudicate" in report:
        report = {**report, "adjudicate": adjudicate}
    for stage in ("recheck", "adjudicate", "materialize"):
        if stage in report:
            out[stage] = _tally(report[stage])
    held = [r.get("reason") for r in adjudicate if r.get("reason")]
    if held:
        out["held_reasons"] = _tally([{"status": reason} for reason in held])
    return out


def tick_scope(config: ScopeConfig, state_root: Path, env: dict[str, str] | None = None, *,
               clock=time.time) -> dict[str, Any]:
    """One maintenance pass for one profile. Never raises; failures are fixed codes."""
    result: dict[str, Any] = {"profile": config.profile, "scope": config.label}
    try:
        with ScopeRuntime(config, state_root, env, clock=clock) as runtime:
            result.update(sanitize_tick(runtime.engine.tick()))  # type: ignore[union-attr]
            if (config.policy is not None and config.policy.adjudicate and runtime.adjudicator is None
                    and result.get("status") == "ok"):
                # Rechecks (and so revocation handling) still ran; review needs the write credential.
                result["adjudicate"] = {"credential_missing": 1}
                result["status"] = "degraded"
    except ScopeUnavailable as exc:
        result.update(status="unavailable", reason=exc.reason)
    except Exception as exc:  # one profile must never stop the others; class only, no message
        result.update(status="error", reason=type(exc).__name__)
    return result


def tick_all(configs: list[ScopeConfig], state_root: Path, env: dict[str, str] | None = None, *,
             clock=time.time) -> dict[str, Any]:
    scopes = [tick_scope(c, state_root, env, clock=clock) for c in configs]
    ok = all(s.get("status") == "ok" or s.get("status") == "disabled" for s in scopes)
    return {"status": "ok" if ok else "degraded", "scopes": scopes}


def scope_status(config: ScopeConfig, state_root: Path, env: dict[str, str] | None = None, *,
                 probe: bool = False, clock=time.time) -> dict[str, Any]:
    """Sanitized operator status from local state; ``probe`` adds one authority health read.

    Output is booleans, counts and fixed codes only. It never contains an endpoint, a token,
    a variable's value, a set name, a candidate or memory id, or any content.
    """
    environ = os.environ if env is None else env
    now = clock()
    policy = config.policy
    out: dict[str, Any] = {
        "profile": config.profile, "scope": config.label,
        "credentials": {"read": bool(environ.get(config.read_token_env)),
                        "write": bool(config.write_token_env and environ.get(config.write_token_env))},
        "policy": None if policy is None else {
            "active": policy.active(now), "expired": not policy.active(now),
            "recheck": policy.recheck, "adjudicate": policy.adjudicate,
            "approve_unique": policy.approve_unique,
            "consolidate_duplicates": policy.consolidate_duplicates,
            "practice": policy.practice, "max_items": policy.max_items, "interval_s": policy.interval_s,
            "owner_digest": _digest(policy.personal_owner)[:16] if policy.personal_owner else None},
        "state": "absent"}
    state_file = state_root / config.profile / "engine.db"
    if state_file.exists():
        try:
            state = State(open_private_db(state_root / config.profile))
        except (OSError, PermissionError):
            out["state"] = "unavailable"
        else:
            try:
                out["state"] = "ok" if state.bind_identity(config.identity) else "scope_mismatch"
                if out["state"] == "ok":
                    out["local"] = state.counts()
                    cursor, due = state.cursor("adjudicate")
                    out["review_cursor"] = {"in_progress": cursor is not None, "next_due_in_s": max(0, int(due - now))}
            finally:
                state.close()
    if probe:
        out["authority"] = _probe(config, environ)
    return out


def _probe(config: ScopeConfig, environ) -> dict[str, Any]:
    read = environ.get(config.read_token_env)
    if not read:
        return {"reachable": False, "reason": "credential_missing"}
    try:
        client = AuthorityClient(config.endpoint, config.namespace, config.workspace, read)
        health = client.health()
    except AuthorityClientError:
        return {"reachable": False, "reason": "unavailable_or_wrong_scope"}
    out = {"reachable": True, "protected_review": health.get("protected_review") is True}
    write = environ.get(config.write_token_env) if config.write_token_env else None
    if write:
        try:
            AuthorityClient(config.endpoint, config.namespace, config.workspace, read, write).health(write=True)
            out["write_credential"] = "accepted"
        except AuthorityClientError:
            out["write_credential"] = "refused_or_unavailable"
    return out


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------
_COMMANDS = ("validate", "status", "tick", "run", "bind", "forget")


def _select(configs: list[ScopeConfig], profiles: list[str] | None) -> list[ScopeConfig]:
    if not profiles:
        return configs
    chosen = [c for c in configs if c.profile in profiles]
    if len(chosen) != len(set(profiles)):
        raise DeploymentError("unknown profile")
    return chosen


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Scoped remote-authority maintenance. Credentials come only from the environment "
                    "variables named in the deployment file.", allow_abbrev=False)
    parser.add_argument("command", choices=_COMMANDS)
    parser.add_argument("--deployment", required=True, metavar="PRIVATE_JSON")
    parser.add_argument("--state-root", required=True, metavar="PRIVATE_DIR")
    parser.add_argument("--profile", action="append", help="limit to one profile (repeatable)")
    parser.add_argument("--probe", action="store_true", help="status: also read authority health")
    parser.add_argument("--confirm", action="store_true", help="approve this one bind/forget")
    parser.add_argument("--max-ticks", type=int, default=1, help="run: passes before exit (1-100000)")
    args = parser.parse_args(argv)
    try:
        configs = _select(load_deployment(args.deployment), args.profile)
        state_root = _private_dir(Path(args.state_root))
        if args.command == "validate":
            result: dict[str, Any] = {"status": "ok", "profiles": [c.profile for c in configs]}
        elif args.command == "status":
            result = {"status": "ok", "scopes": [scope_status(c, state_root, probe=args.probe)
                                                 for c in configs]}
        elif args.command == "tick":
            result = tick_all(configs, state_root)
        elif args.command == "run":
            if not 1 <= args.max_ticks <= 100000:
                raise ValueError("max-ticks")
            passes = []
            for count in range(args.max_ticks):
                passes.append(tick_all(configs, state_root))
                if count + 1 < args.max_ticks:
                    time.sleep(min(min((c.policy.interval_s if c.policy else 60) for c in configs), 60))
            result = {"status": passes[-1]["status"], "passes": passes}
        else:
            if len(configs) != 1:
                raise DeploymentError("bind and forget need exactly one --profile")
            raw = sys.stdin.buffer.read(1048577)
            if len(raw) > 1048576:
                raise ValueError("request too large")
            payload = json.loads(raw or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("object required")
            with ScopeRuntime(configs[0], state_root) as runtime:
                if args.command == "bind":
                    result = runtime.engine.bind(  # type: ignore[union-attr]
                        payload["set_id"], payload["ids"], confirm=args.confirm,
                        request_id=payload["request_id"], selection=payload.get("selection"))
                else:
                    result = runtime.engine.forget(  # type: ignore[union-attr]
                        payload["set_id"], confirm=args.confirm, request_id=payload["request_id"])
                # A bind echoes pinned ids; an operator command returns counts only.
                result = {"status": result["status"], **({"pins": len(result["refs"])}
                                                         if "refs" in result else {})}
        output = json.dumps(result, allow_nan=False)
    except (ScopeUnavailable, WorkingSetConflict) as exc:
        print("Maintenance refused: " + getattr(exc, "reason", "conflict"), file=sys.stderr)
        return 2
    except Exception:
        # Paths, tokens and rejected inputs may be private.
        print("Maintenance refused: check the deployment file, state directory, credentials and "
              "confirmation.", file=sys.stderr)
        return 2
    print(output)
    bad = ("unavailable", "degraded", "not_found", "invalidated", "scope_mismatch")
    return 1 if result.get("status") in bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
