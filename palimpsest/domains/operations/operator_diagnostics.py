"""Local operator-only, content-free incident packaging; no remote probes."""

import hashlib
import importlib.metadata
import json
import re
import sqlite3
import sys

from palimpsest.store import Store


def bundle(path, *, trusted_local_admin_consent=False):
    """Read existing-only SQLite after explicit local filesystem authority."""
    if trusted_local_admin_consent is not True:
        raise PermissionError("local_admin_consent_required")
    report = {
        "version": "operator-diagnostics-v1",
        "authority": "trusted_local_filesystem",
        "status": "partial",
        "live_adapters_verified": False,
        "runtime": {
            "python": list(sys.version_info[:3]),
            "sqlite": list(sqlite3.sqlite_version_info),
        },
        "configuration": None,
        "store": None,
        "errors": [],
    }
    distribution_status = "available"
    try:
        version = importlib.metadata.version("palimpsest-memory")
    except importlib.metadata.PackageNotFoundError:
        # An unpackaged source checkout has no installed distribution identity.
        version = None
        distribution_status = "not_installed"
    except Exception:
        version = None
    if distribution_status != "not_installed" and (
        type(version) is not str
        or len(version) > 40
        or not re.fullmatch(
            r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:(?:a|b|rc)[0-9]{1,6})?", version
        )
    ):
        version = None
        distribution_status = "unavailable"
        report["errors"].append("package_version_unavailable")
    report["runtime"]["installed_distribution"] = version
    report["runtime"]["distribution_status"] = distribution_status
    try:
        health = Store(path, read_only=True, initialize=False).health()
    except Exception:
        # No retry, trace, path or provider error text in an export artifact.
        report["errors"].append("store_unavailable")
        return report
    names = (
        "active_facts",
        "episodes",
        "entities",
        "low_trust_facts",
        "canaries_planted",
        "canary_leaks",
    )
    if (
        type(health) is not dict
        or health.get("status") != "ok"
        or health.get("integrity_check") != "ok"
        or type(health.get("journal_mode")) is not str
        or health["journal_mode"]
        not in {"wal", "delete", "truncate", "persist", "memory", "off"}
        or any(
            type(health.get(name)) is not int or not 0 <= health[name] < 2**63
            for name in names
        )
    ):
        report["errors"].append("store_invalid")
        return report
    configuration = {
        "read_only": True,
        "initialize": False,
        "journal_mode": health["journal_mode"],
    }
    fingerprint = hashlib.sha256(
        json.dumps(configuration, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    report["configuration"] = {**configuration, "fingerprint_sha256": fingerprint}
    report["store"] = {
        "status": "ok",
        "counter_scope": "database_global",
        "counters": {name: health[name] for name in names},
    }
    report["status"] = "partial" if report["errors"] else "complete"
    return report
