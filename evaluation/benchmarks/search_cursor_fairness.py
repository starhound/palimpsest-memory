"""Controlled concurrent load scenario for bounded search-page snapshots."""

from __future__ import annotations

import json
import os
import platform
import statistics
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier

from contracts.operations import AuthorizationError
from palimpsest import search_pagination as paging
from palimpsest.service import Service
from palimpsest.store import Store


def _principal(service, index):
    agent = f"cursor-load-agent-{index:02d}"
    token = f"cursor-load-token-{index:02d}"
    issued = service.security.provision(
        agent, "load-test", "cursor-load", "admin", token=token
    )
    return service.security.authenticate(issued["token"])


def _summary(durations):
    ordered = sorted(durations)
    p95 = ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]
    return {
        "count": len(ordered),
        "median_ms": round(statistics.median(ordered) * 1000, 3),
        "p95_ms": round(p95 * 1000, 3),
        "max_ms": round(ordered[-1] * 1000, 3),
    }


def _concurrent_round(service, principals, args):
    barrier = Barrier(len(principals))

    def request(principal):
        barrier.wait(timeout=10)
        started = time.perf_counter()
        try:
            result = service.dispatch("search_page", args, principal=principal)
            return {
                "principal": principal.agent,
                "result": result,
                "error": None,
                "seconds": time.perf_counter() - started,
            }
        except paging.CursorError as exc:
            return {
                "principal": principal.agent,
                "result": None,
                "error": str(exc),
                "seconds": time.perf_counter() - started,
            }

    with ThreadPoolExecutor(max_workers=len(principals)) as pool:
        return list(pool.map(request, principals))


def run_benchmark(*, principal_count=8, snapshot_rows=6, page_size=2):
    """Return deterministic admission/fairness outcomes and measured latencies."""
    if principal_count < 2 or principal_count > 16 or snapshot_rows <= page_size:
        raise ValueError("invalid benchmark dimensions")
    old_limit = os.environ.get("PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT")
    os.environ["PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT"] = "4"
    try:
        with tempfile.TemporaryDirectory(prefix="search-cursor-fairness-") as tmp:
            store = Store(
                Path(tmp) / "memory.db",
                namespace="cursor-load",
                workspace="cursor-load",
            )
            service = Service(store, require_principal=True)
            principals = [
                _principal(service, index) for index in range(principal_count)
            ]
            for principal in principals:
                for row in range(snapshot_rows):
                    content = f"Cedar backup evidence for {principal.agent} row {row}"
                    saved = store.remember(
                        content,
                        "synthetic-cursor-load",
                        visibility="private",
                        owner_agent=principal.agent,
                        owner_deployment=principal.deployment,
                    )
                    store.provenance_repair(saved["id"], user_confirmed=True)

            args = {"query": "Cedar backup", "limit": page_size}
            rounds = []
            admitted = {principal.agent: 0 for principal in principals}
            refused = {principal.agent: 0 for principal in principals}
            successful_pages = {}
            for number in range(1, 4):
                attempts = _concurrent_round(service, principals, args)
                successes = [item for item in attempts if item["result"] is not None]
                failures = [item for item in attempts if item["error"] is not None]
                for item in successes:
                    result = item["result"]
                    admitted[item["principal"]] += 1
                    successful_pages.setdefault(item["principal"], result)
                    if result["snapshot_result_count"] != snapshot_rows:
                        raise AssertionError(
                            "snapshot did not contain the complete fixture"
                        )
                    if result["next_cursor"] is None:
                        raise AssertionError("expected a continuation cursor")
                    serialized = json.dumps(result, sort_keys=True)
                    for principal in principals:
                        marker = principal.agent
                        if marker == item["principal"]:
                            continue
                        if marker in serialized:
                            raise AssertionError(
                                "response leaked another principal identity"
                            )
                    if item["principal"] in result["next_cursor"]:
                        raise AssertionError("cursor contains principal identity")
                    own_marker = item["principal"]
                    if not all(
                        own_marker in row["content"] for row in result["results"]
                    ):
                        raise AssertionError(
                            "private result was not scoped to its owner"
                        )
                for item in failures:
                    refused[item["principal"]] += 1
                    if "capacity unavailable" not in item["error"]:
                        raise AssertionError("unexpected load refusal")
                rounds.append(
                    {
                        "round": number,
                        "admitted": len(successes),
                        "refused": len(failures),
                        "latency": _summary([item["seconds"] for item in attempts]),
                    }
                )

            if any(admitted[name] != 2 or refused[name] != 1 for name in admitted):
                raise AssertionError("concurrent quota scheduling was not fair")
            with store._connection() as db:
                occupied = db.execute(
                    "SELECT count(*) FROM search_page_snapshots"
                ).fetchone()[0]
            if occupied != paging.MAX_SNAPSHOTS:
                raise AssertionError(
                    "expected all aggregate snapshot slots to be occupied"
                )

            # Existing cursors remain complete and usable even at aggregate capacity.
            continuation_counts = {}
            for agent, first in successful_pages.items():
                principal = next(item for item in principals if item.agent == agent)
                rows = list(first["results"])
                cursor = first["next_cursor"]
                while cursor:
                    page = service.dispatch(
                        "search_page", {**args, "cursor": cursor}, principal=principal
                    )
                    if page["snapshot_result_count"] != snapshot_rows:
                        raise AssertionError(
                            "continuation changed complete snapshot size"
                        )
                    rows.extend(page["results"])
                    cursor = page["next_cursor"]
                continuation_counts[agent] = len(rows)
            if any(count != snapshot_rows for count in continuation_counts.values()):
                raise AssertionError("complete-or-refuse snapshot was truncated")

            # Revocation blocks a cached principal's continuation; expired rows
            # are lazily reclaimed, after which every remaining live principal
            # can start a fresh complete snapshot.
            revoked = principals[0]
            service.security.revoke(revoked.credential_id, actor=revoked)
            try:
                service.dispatch(
                    "search_page",
                    {**args, "cursor": successful_pages[revoked.agent]["next_cursor"]},
                    principal=revoked,
                )
            except AuthorizationError:
                pass
            else:
                raise AssertionError("revoked principal continued a cursor")
            with store._connection(write=True) as db:
                db.execute("UPDATE search_page_snapshots SET expires=0")
            live_principals = principals[1:]
            recovered = _concurrent_round(service, live_principals, args)
            if any(item["result"] is None for item in recovered):
                raise AssertionError(
                    "expired snapshots did not restore admission capacity"
                )

            # Adversarial arrival schedule: four established live principals
            # each consume their full quota before three late principals arrive.
            # This records the bounded aggregate-capacity starvation window and
            # proves that expiry restores complete-snapshot admission.
            with store._connection(write=True) as db:
                db.execute("UPDATE search_page_snapshots SET expires=0")
            early = principals[1:5]
            early_counts = {principal.agent: 0 for principal in early}
            for _ in range(4):
                attempts = _concurrent_round(service, early, args)
                if any(item["result"] is None for item in attempts):
                    raise AssertionError(
                        "early-arrival principal hit its quota too soon"
                    )
                for item in attempts:
                    early_counts[item["principal"]] += 1
            late = principals[5:]
            late_attempts = _concurrent_round(service, late, args)
            if any(item["result"] is not None for item in late_attempts):
                raise AssertionError(
                    "late arrivals unexpectedly exceeded aggregate capacity"
                )
            if any(
                "capacity unavailable" not in item["error"] for item in late_attempts
            ):
                raise AssertionError(
                    "late arrivals failed for a reason other than capacity"
                )
            with store._connection(write=True) as db:
                db.execute("UPDATE search_page_snapshots SET expires=0")
            late_recovery = _concurrent_round(service, late, args)
            if any(item["result"] is None for item in late_recovery):
                raise AssertionError(
                    "expired early snapshots did not admit late principals"
                )

            live_admissions = list(admitted.values())
            square_sum = sum(value * value for value in live_admissions)
            jain = (sum(live_admissions) ** 2) / (len(live_admissions) * square_sum)
            return {
                "scenario": "concurrent_fixed_snapshot_principal_quota_v1",
                "baseline_commit": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], text=True
                ).strip(),
                "measured_at_utc": datetime.now(timezone.utc).isoformat(),
                "python_version": platform.python_version(),
                "platform": platform.platform(),
                "principal_count": principal_count,
                "rows_per_snapshot": snapshot_rows,
                "page_size": page_size,
                "principal_quota": 4,
                "aggregate_capacity": paging.MAX_SNAPSHOTS,
                "rounds": rounds,
                "admitted_per_principal": admitted,
                "refused_per_principal": refused,
                "admission_jain_fairness": round(jain, 6),
                "identity_isolation": "passed",
                "complete_or_refuse": "passed",
                "continuation_counts": continuation_counts,
                "revocation_and_expiry_recovery": {
                    "revoked_continuation": "refused",
                    "live_principals_re_admitted": len(recovered),
                    "live_principals_expected": len(live_principals),
                },
                "late_arrival_starvation": {
                    "early_principals": len(early),
                    "early_snapshots_per_principal": early_counts,
                    "aggregate_slots_used": paging.MAX_SNAPSHOTS,
                    "late_principals": len(late),
                    "late_admitted_while_full": sum(
                        item["result"] is not None for item in late_attempts
                    ),
                    "late_refused_while_full": sum(
                        item["error"] is not None for item in late_attempts
                    ),
                    "latency_while_full": _summary(
                        [item["seconds"] for item in late_attempts]
                    ),
                    "late_admitted_after_expiry": sum(
                        item["result"] is not None for item in late_recovery
                    ),
                    "latency_after_expiry": _summary(
                        [item["seconds"] for item in late_recovery]
                    ),
                },
            }
    finally:
        if old_limit is None:
            os.environ.pop("PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT", None)
        else:
            os.environ["PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT"] = old_limit


if __name__ == "__main__":
    print(json.dumps(run_benchmark(), indent=2, sort_keys=True))
