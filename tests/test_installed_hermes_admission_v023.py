"""Offline installed-wheel checks for pinned Hermes turns.

Set PALIMPSEST_ADMISSION_RELAY=1 to include the host pin's shipped relayed-login path: the 064c pin runs
its signed-in session relay matrix and exact evidence check, while the 4f198 pin runs the dashboard ticket/queued-submission check.
This mode also needs pytest and pytest-asyncio in the designated host dependency site. The default retains
the base-only direct-turn check.

PALIMPSEST_ADMISSION_HOST_COMMIT may opt into the exact 064c0c9d or 4f198968 commit; unset means 4f198968.
The opt-in run archives only the tracked supported Hermes tree, prepares that disposable host with the
released wheel's shipped patch, and executes a focused acceptance suite in fresh child interpreters. It
never uses the Palimpsest checkout as an import source or contacts a live authority. MCP SDK 1.x is an
explicit test-runner dependency exposed through a private compatibility overlay; it is not a host-code
patch or a network install.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path

from tests.test_released_upgrade import PINS

ROOT = Path(__file__).resolve().parents[1]
HERMES_SOURCE = os.environ.get("PALIMPSEST_HERMES_ADMISSION_SOURCE")
HOST_SITE = os.environ.get("PALIMPSEST_ADMISSION_SITE")
WHEELS = os.environ.get("PALIMPSEST_RELEASED_WHEELS")
SCRATCH = os.environ.get("TMPDIR")
DEFAULT_HOST_COMMIT = "4f19896848cf7d09d934ec99c12f1c2e6c7de6ec"
HOST_TREES = {
    "064c0c9df2d1df27a813b5978bcd11fd757dcb2d": "cafe8345752c572fa74e948fd2df5e61d61eed22",
    DEFAULT_HOST_COMMIT: "7855a0fa8d9dd1c9bf3c375fcc4838068df1daf3",
}
HOST_COMMIT = os.environ.get("PALIMPSEST_ADMISSION_HOST_COMMIT", DEFAULT_HOST_COMMIT)
if HOST_COMMIT not in HOST_TREES:
    raise RuntimeError(
        "PALIMPSEST_ADMISSION_HOST_COMMIT must be one of the two exact supported pins"
    )
HOST_TREE = HOST_TREES[HOST_COMMIT]
CONTEXT_BOUND_DISPATCH_COMMIT = DEFAULT_HOST_COMMIT
VERSIONS = ("0.21.0", "0.22.0")
EXPECTED_SUCCESS_CASE_IDS = (
    "tests.hermes_admission_acceptance.CaseInventoryGate.test_same_count_replacement_is_rejected",
    "tests.hermes_admission_acceptance.InstalledWheelLifecycle.test_cross_profile_and_revoked_grant_withhold_exact_evidence",
    "tests.hermes_admission_acceptance.InstalledWheelLifecycle.test_opt_out_removes_the_tool_without_authority_requests",
    "tests.hermes_admission_acceptance.InstalledWheelLifecycle.test_ordinary_prefetch_recall_still_returns_the_synthetic_record",
    "tests.hermes_admission_acceptance.InstalledWheelLifecycle.test_real_turn_returns_the_exact_independently_read_witness",
)
if HOST_COMMIT == CONTEXT_BOUND_DISPATCH_COMMIT:
    EXPECTED_SUCCESS_CASE_IDS += (
        "tests.hermes_admission_acceptance.LateToolThreads.test_a_worker_resolving_after_its_turn_ended_during_a_later_turn_is_refused",
    )
EXPECTED_SUCCESS_CASE_IDS += (
    "tests.hermes_admission_acceptance.UnsupportedSurfaces.test_shared_room_group_author_synthetic_and_subagent_turns",
)
RELAY_MODE = os.environ.get("PALIMPSEST_ADMISSION_RELAY", "0")
if RELAY_MODE == "1":
    if HOST_COMMIT == CONTEXT_BOUND_DISPATCH_COMMIT:
        EXPECTED_SUCCESS_CASE_IDS += (
            "tests.hermes_dashboard_queue_acceptance.DashboardQueueAcceptance.test_ticket_to_queued_evidence_and_logout",
        )
    else:
        EXPECTED_SUCCESS_CASE_IDS += (
            "tests.hermes_dashboard_queue_acceptance.SessionRelayEvidence.test_owner_reconnect_and_revocation",
        )
CANDIDATE_GRANT_IDS = (
    "tests.hermes_admission_acceptance.Grants.test_missing_wrong_actor_wrong_scope_and_unsafe_grants_are_refused",
    "tests.hermes_admission_acceptance.Grants.test_the_dashboard_grant_does_not_enable_chat",
    "tests.hermes_admission_acceptance.Revocation.test_admission_does_not_outlive_its_turn",
    "tests.hermes_admission_acceptance.Revocation.test_browser_credential_rotation_before_the_call",
    "tests.hermes_admission_acceptance.Revocation.test_browser_credential_rotation_during_the_authority_read",
    "tests.hermes_admission_acceptance.Revocation.test_grant_regeneration_and_removal_during_the_read",
    "tests.hermes_admission_acceptance.Revocation.test_identity_change_on_the_socket_during_the_read",
    "tests.hermes_admission_acceptance.Revocation.test_read_credential_rotation_during_the_read",
    "tests.hermes_admission_acceptance.Revocation.test_socket_closed_or_session_replaced_during_the_read",
)
EXPECTED_RESTART_CASE_IDS = (
    "tests.hermes_restart_acceptance.FreshHostRestartAcceptance."
    "test_owner_binding_survives_restart_and_stale_or_revoked_grants_are_not_recreated",
)
LEGACY_RELAY_CASE_IDS = (
    "tests/hermes_relay_acceptance.py::test_a_verified_relayed_login_is_admitted_with_its_own_provider_issuer_user_and_profile",
    "tests/hermes_relay_acceptance.py::test_late_revocation_ends_the_admission_at_once_and_a_new_turn_is_refused",
    "tests/hermes_relay_acceptance.py::test_a_dashboard_that_stops_renewing_loses_the_admission_after_the_lease",
    "tests/hermes_relay_acceptance.py::test_the_lease_outlives_a_slow_renewal_but_not_a_missing_one",
    "tests/hermes_relay_acceptance.py::test_disconnect_and_reconnect_never_revive_an_earlier_admission",
    "tests/hermes_relay_acceptance.py::test_egress_after_the_socket_closes_is_refused",
    "tests/hermes_relay_acceptance.py::test_a_session_that_was_replaced_or_closed_ends_the_admission",
    "tests/hermes_relay_acceptance.py::test_groups_and_other_profiles_are_refused[override0-not_a_webapp_login]",
    "tests/hermes_relay_acceptance.py::test_groups_and_other_profiles_are_refused[override1-relayed_profile_mismatch]",
    "tests/hermes_relay_acceptance.py::test_groups_and_other_profiles_are_refused[override2-None]",
    "tests/hermes_relay_acceptance.py::test_a_login_that_is_not_the_owner_is_relayed_as_before_but_never_admitted",
    "tests/hermes_relay_acceptance.py::test_native_and_internal_sockets_carry_no_login[identity0]",
    "tests/hermes_relay_acceptance.py::test_native_and_internal_sockets_carry_no_login[identity1]",
    "tests/hermes_relay_acceptance.py::test_a_socket_the_browser_credential_did_not_admit_carries_no_login",
    "tests/hermes_relay_acceptance.py::test_a_credential_that_was_replaced_before_the_dial_carries_no_login",
    "tests/hermes_relay_acceptance.py::test_forged_or_stale_references_on_a_native_identity_are_never_a_login",
    "tests/hermes_relay_acceptance.py::test_a_gateway_that_does_not_know_the_verbs_still_serves_the_chat_unverified",
    "tests/hermes_relay_acceptance.py::test_the_control_verbs_refuse_everything_but_the_exact_owner_envelope",
    "tests/hermes_relay_acceptance.py::test_a_relay_reference_needs_the_dashboard_mark",
)

_INSTALLED_BOOTSTRAP = r"""
import importlib
import importlib.metadata
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import unittest

host = Path(os.environ["PALIMPSEST_ADMISSION_HOST"]).resolve()
wheel_site = Path(os.environ["PALIMPSEST_ADMISSION_WHEEL_SITE"]).resolve()
compat_site = Path(os.environ["PALIMPSEST_ADMISSION_COMPAT_SITE"]).resolve()
compat_source = Path(os.environ["PALIMPSEST_ADMISSION_COMPAT_SOURCE"]).resolve()
host_site = Path(os.environ["PALIMPSEST_ADMISSION_SITE"]).resolve()
expected_mcp = os.environ["PALIMPSEST_ADMISSION_COMPAT_MCP_VERSION"]
tests_root = Path(os.environ["PALIMPSEST_ADMISSION_TEST_ROOT"]).resolve() / "tests"
relay_enabled = os.environ["PALIMPSEST_ADMISSION_RELAY"] == "1"
expected_version = os.environ["PALIMPSEST_ADMISSION_EXPECTED_VERSION"]
host_commit = os.environ["PALIMPSEST_ADMISSION_HOST_COMMIT"]
expected_context_binding = os.environ["PALIMPSEST_ADMISSION_EXPECTED_CONTEXT_BINDING"] == "1"
expected_relay_ids = tuple(json.loads(os.environ.get("PALIMPSEST_ADMISSION_EXPECTED_RELAY_CASE_IDS", "[]")))
expected_ids = tuple(json.loads(os.environ["PALIMPSEST_ADMISSION_EXPECTED_CASE_IDS"]))
expected_restart_ids = tuple(json.loads(os.environ["PALIMPSEST_ADMISSION_EXPECTED_RESTART_CASE_IDS"]))

# Keep only stdlib paths from the isolated runtime and explicitly order the pinned host,
# installed wheel, existing test-runner compatibility packages, then the designated host deps.
stdlib = [entry for entry in sys.path if entry and "site-packages" not in entry
          and "dist-packages" not in entry]
ordered = [host, wheel_site, compat_site, host_site]
sys.path[:] = list(dict.fromkeys([str(path) for path in ordered] + stdlib))
if str(Path(os.environ["PALIMPSEST_ADMISSION_TEST_ROOT"]).resolve()) in {
        str(Path(entry).resolve()) for entry in sys.path if entry}:
    raise RuntimeError("Palimpsest checkout root must not be an import path")

# Load only the repository's tests package while keeping its checkout root off sys.path.
spec = importlib.util.spec_from_file_location(
    "tests", tests_root / "__init__.py", submodule_search_locations=[str(tests_root)])
package = importlib.util.module_from_spec(spec)
sys.modules["tests"] = package
spec.loader.exec_module(package)

import hermes_bootstrap  # noqa: F401 - use the archived host's normal bootstrap first
import mcp
import palimpsest
from integrations.hermes import admission, authority, authority_store


def inside(module, root):
    filename = getattr(module, "__file__", None)
    if not filename or not Path(filename).resolve().is_relative_to(root):
        raise RuntimeError(f"unexpected module origin for {module.__name__}: {filename}")


def audit(stage):
    if any(Path(p).resolve() == tests_root.parent for p in sys.path if p):
        raise RuntimeError(f"checkout root added to import path at {stage}")
    if importlib.metadata.version("palimpsest-memory") != expected_version:
        raise RuntimeError(f"unexpected installed distribution version at {stage}")
    if importlib.metadata.version("mcp") != expected_mcp or not expected_mcp.startswith("1."):
        raise RuntimeError(f"unexpected test-runner MCP 1.x SDK at {stage}")
    inside(mcp, compat_source)
    for module in (palimpsest, admission, authority, authority_store):
        inside(module, wheel_site)
    for name in ("agent", "hermes_cli", "tui_gateway"):
        module = importlib.import_module(name)
        inside(module, host)
    for name, module in tuple(sys.modules.items()):
        if module is None or not hasattr(module, "__file__"):
            continue
        if name == "palimpsest" or name.startswith("palimpsest.") or name.startswith("integrations.hermes"):
            inside(module, wheel_site)
        elif name == "agent" or name.startswith("agent.") or name == "hermes_cli" \
                or name.startswith("hermes_cli.") or name == "tui_gateway" or name.startswith("tui_gateway."):
            inside(module, host)
        elif relay_enabled and (name == "gateway" or name.startswith("gateway.")
                                or name == "plugins.dashboard_auth.basic"):
            inside(module, host)
        elif name == "tests" or name.startswith("tests."):
            inside(module, tests_root)
    if "tests" not in sys.modules or not Path(sys.modules["tests"].__file__).resolve().is_relative_to(tests_root):
        raise RuntimeError("acceptance tests were not loaded from the project test tree")


audit("before acceptance")
module = importlib.import_module("tests.hermes_admission_acceptance")
"""
_RUN_ACCEPTANCE = _INSTALLED_BOOTSTRAP + r"""
require_exact_case_ids = module.require_exact_case_ids
loader = unittest.defaultTestLoader
inventory_suite = loader.loadTestsFromTestCase(module.CaseInventoryGate)

# Prove the inventory regression catches a same-count replacement under a count-only mutant.
original_gate = module.require_exact_case_ids

def count_only_gate(expected, actual, *, label="case"):
    if len(tuple(expected)) != len(tuple(actual)):
        raise AssertionError(f"{label} count mismatch")

module.require_exact_case_ids = count_only_gate
try:
    mutant_result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(
        loader.loadTestsFromTestCase(module.CaseInventoryGate))
finally:
    module.require_exact_case_ids = original_gate
mutation_detected = (
    mutant_result.testsRun == 1
    and len(mutant_result.failures) == 1
    and len(mutant_result.errors) == 0
    and len(mutant_result.skipped) == 0
    and len(mutant_result.expectedFailures) == 0
    and len(mutant_result.unexpectedSuccesses) == 0
)
if not mutation_detected:
    raise RuntimeError("same-count replacement mutation was not detected")

# Verify the exact denial contract rejects both an added response field and forbidden RPC traffic.
refusal_probe = module.Fixture("assertNoAuthorityTraffic")
minimal_denial = {"status": "unavailable", "reason": "surface_unsupported"}

def refusal_mutant_is_detected(result, calls):
    refusal_probe.calls = calls
    try:
        refusal_probe.assertMinimalSurfaceRefusal(result)
    except AssertionError:
        return True
    return False

extra_field_mutation_detected = refusal_mutant_is_detected(
    {**minimal_denial, "debug": "leak"}, [])
authority_traffic_mutation_detected = refusal_mutant_is_detected(
    minimal_denial, ["memory_search_hybrid"])
if not extra_field_mutation_detected or not authority_traffic_mutation_detected:
    raise RuntimeError("minimal refusal negative control was not detected")

revision = admission.REVISIONS[host_commit]
base_paths = admission._patch_names(revision.base_patch)
relay_patches = admission.relay_sequence(revision) if relay_enabled else []
patch_paths = {
    "direct_turn": sorted(admission.ADMISSION_PATHS & base_paths),
    "queued_local_submission": sorted(admission.QUEUED_ADMISSION_PATHS & base_paths),
    "relayed_login": sorted(admission._patch_names(relay_patches[0])) if relay_patches else [],
    "dashboard_ticket_queue": sorted(admission._patch_names(relay_patches[1])) if len(relay_patches) == 2 else [],
}

# Context-bound executor propagation is present only on the newer pin. Detect the actual pinned module,
# verify the known capability, and leave the LateToolThreads skip guard untouched.
context_bound_dispatch = module._binds_by_dispatch_context()
if context_bound_dispatch != expected_context_binding:
    raise RuntimeError(
        f"pinned host context-binding mismatch: expected={expected_context_binding} "
        f"observed={context_bound_dispatch}"
    )
late_suite = (
    loader.loadTestsFromName(
        "LateToolThreads.test_a_worker_resolving_after_its_turn_ended_during_a_later_turn_is_refused",
        module,
    )
    if context_bound_dispatch else unittest.TestSuite()
)
shared_suite = loader.loadTestsFromName(
    "UnsupportedSurfaces.test_shared_room_group_author_synthetic_and_subagent_turns", module)
suite = unittest.TestSuite((
    inventory_suite,
    loader.loadTestsFromTestCase(module.InstalledWheelLifecycle),
    late_suite,
    shared_suite,
))
if relay_enabled:
    dashboard = importlib.import_module("tests.hermes_dashboard_queue_acceptance")
    relay_test = dashboard.DashboardQueueAcceptance if context_bound_dispatch else dashboard.SessionRelayEvidence
    suite.addTests(loader.loadTestsFromTestCase(relay_test))
if expected_version == "0.23.0":
    suite.addTests(loader.loadTestsFromTestCase(module.Grants))
    suite.addTests(loader.loadTestsFromTestCase(module.Revocation))


def flatten_cases(test_suite):
    for test in test_suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten_cases(test)
        else:
            yield test


case_ids = [case.id() for case in flatten_cases(suite)]
require_exact_case_ids(expected_ids, case_ids, label="discovered")


class InventoryResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.success_ids = []
        self.failure_ids = []
        self.error_ids = []
        self.skip_ids = []

    def addSuccess(self, test):
        self.success_ids.append(test.id())
        super().addSuccess(test)

    def addFailure(self, test, err):
        self.failure_ids.append(test.id())
        super().addFailure(test, err)

    def addError(self, test, err):
        self.error_ids.append(test.id())
        super().addError(test, err)

    def addSkip(self, test, reason):
        self.skip_ids.append(test.id())
        super().addSkip(test, reason)


result = unittest.TextTestRunner(stream=sys.stderr, verbosity=2, resultclass=InventoryResult).run(suite)
restart_module = importlib.import_module("tests.hermes_restart_acceptance")
restart_suite = loader.loadTestsFromTestCase(restart_module.FreshHostRestartAcceptance)
restart_case_ids = [case.id() for case in flatten_cases(restart_suite)]
require_exact_case_ids(expected_restart_ids, restart_case_ids, label="restart discovered")
restart_result = unittest.TextTestRunner(
    stream=sys.stderr, verbosity=2, resultclass=InventoryResult
).run(restart_suite)
restart_report = restart_module.RESTART_ACCEPTANCE_SUMMARY
relay_summary = None
relay_inventory_ok = True
if relay_enabled and not context_bound_dispatch:
    import pytest

    class RelayInventory:
        def __init__(self):
            self.case_ids = []
            self.success_ids = []
            self.failure_ids = []
            self.error_ids = []
            self.skip_ids = []

        def pytest_collection_finish(self, session):
            self.case_ids = [item.nodeid for item in session.items]

        def pytest_runtest_logreport(self, report):
            nodeid = report.nodeid
            if report.when == "call" and report.passed:
                self.success_ids.append(nodeid)
            elif report.skipped:
                self.skip_ids.append(nodeid)
            elif report.failed:
                target = self.failure_ids if report.when == "call" else self.error_ids
                if nodeid not in target:
                    target.append(nodeid)

    relay_inventory = RelayInventory()
    relay_exit = pytest.main(
        ["-q", "-p", "no:cacheprovider", "--import-mode=importlib", "--rootdir", str(tests_root.parent),
         str(tests_root / "hermes_relay_acceptance.py")],
        plugins=[relay_inventory],
    )
    relay_summary = {
        "case_ids": relay_inventory.case_ids,
        "success_ids": relay_inventory.success_ids,
        "failure_ids": relay_inventory.failure_ids,
        "error_ids": relay_inventory.error_ids,
        "skip_ids": relay_inventory.skip_ids,
        "return_code": int(relay_exit),
    }
    relay_inventory_ok = (
        relay_summary["case_ids"] == list(expected_relay_ids)
        and relay_summary["success_ids"] == list(expected_relay_ids)
        and relay_summary["failure_ids"] == []
        and relay_summary["error_ids"] == []
        and relay_summary["skip_ids"] == []
        and relay_summary["return_code"] == 0
    )

audit("after acceptance")
success_ids = result.success_ids
require_exact_case_ids(expected_ids, success_ids, label="addSuccess")
summary = {
    "host_commit": host_commit,
    "dispatch_context_binding": context_bound_dispatch,
    "patch_paths": patch_paths,
    "version": expected_version,
    "mcp_version": expected_mcp,
    "mcp_source": str(compat_source),
    "case_ids": case_ids,
    "success_ids": success_ids,
    "restart_case_ids": restart_case_ids,
    "restart_success_ids": restart_result.success_ids,
    "restart_failure_ids": restart_result.failure_ids,
    "restart_error_ids": restart_result.error_ids,
    "restart_skip_ids": restart_result.skip_ids,
    "restart_tests_run": restart_result.testsRun,
    "restart_failures": len(restart_result.failures),
    "restart_errors": len(restart_result.errors),
    "restart_skips": len(restart_result.skipped),
    "restart_expected_failures": len(restart_result.expectedFailures),
    "restart_unexpected_successes": len(restart_result.unexpectedSuccesses),
    "restart_report": restart_report,
    "failure_ids": result.failure_ids,
    "error_ids": result.error_ids,
    "skip_ids": result.skip_ids,
    "relay_matrix": relay_summary,
    "relay_matrix_exact_and_green": relay_inventory_ok,
    "same_count_replacement_mutation_detected": mutation_detected,
    "extra_field_mutation_detected": extra_field_mutation_detected,
    "authority_traffic_mutation_detected": authority_traffic_mutation_detected,
    "tests_run": result.testsRun,
    "failures": len(result.failures),
    "errors": len(result.errors),
    "skips": len(result.skipped),
    "expected_failures": len(result.expectedFailures),
    "unexpected_successes": len(result.unexpectedSuccesses),
}
print("PALIMPSEST_ADMISSION_RESULT=" + json.dumps(summary, sort_keys=True))
strict_success = (
    result.wasSuccessful()
    and result.testsRun == len(expected_ids)
    and len(result.failures) == 0
    and len(result.errors) == 0
    and len(result.skipped) == 0
    and len(result.expectedFailures) == 0
    and len(result.unexpectedSuccesses) == 0
    and result.success_ids == list(expected_ids)
    and restart_result.wasSuccessful()
    and restart_result.testsRun == len(expected_restart_ids)
    and restart_result.success_ids == list(expected_restart_ids)
    and restart_result.failure_ids == []
    and restart_result.error_ids == []
    and restart_result.skip_ids == []
    and len(restart_result.expectedFailures) == 0
    and len(restart_result.unexpectedSuccesses) == 0
    and relay_inventory_ok
)
raise SystemExit(0 if strict_success else 1)
"""


def expected_admission_ids(version: str) -> tuple[str, ...]:
    if version == "0.23.0":
        return EXPECTED_SUCCESS_CASE_IDS + CANDIDATE_GRANT_IDS
    return EXPECTED_SUCCESS_CASE_IDS


def check_restart_transport(report, host_commit, relay):
    """Require a separate transport-specific child, not just a relay-enabled install."""
    direct = report["fresh_host_processes"]
    if (host_commit not in HOST_TREES or len(direct) != 4
            or any(type(pid) is not int or pid <= 0 for pid in direct) or len(set(direct)) != 4):
        raise AssertionError("invalid direct restart inventory")
    child = report["relay_child"]
    if not relay:
        if child is not None:
            raise AssertionError("unexpected relay in direct-only rehearsal")
        return
    expected = "dashboard-queue" if host_commit == CONTEXT_BOUND_DISPATCH_COMMIT else "session-relay"
    if (not isinstance(child, dict) or child.get("transport") != expected
            or type(child.get("pid")) is not int or child["pid"] <= 0 or child["pid"] in direct):
        raise AssertionError(f"missing distinct {expected} restart child")


@unittest.skipUnless(
    HERMES_SOURCE and HOST_SITE and WHEELS and SCRATCH,
    "set the pinned Hermes source, host dependency site, and offline release-wheel directory",
)
class InstalledHermesAdmission(unittest.TestCase):
    """Clean 0.22.0 install plus an actual 0.21.0 to 0.22.0 offline upgrade."""

    maxDiff = None
    wheel_pins = PINS

    def _run(
        self, args, *, cwd: Path, env: dict[str, str], timeout: int = 600
    ) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [str(arg) for arg in args],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-5000:])
        return result

    def _scratch(self, prefix: str):
        scratch = Path(SCRATCH).resolve()
        self.assertTrue(scratch.is_dir(), "the configured TMPDIR must exist")
        return tempfile.TemporaryDirectory(prefix=prefix, dir=scratch)

    def _environment(self, root: Path) -> dict[str, str]:
        home = root / "home"
        hermes_home = root / "hermes-home"
        temporary = root / "tmp"
        for path in (home, hermes_home, temporary):
            path.mkdir(mode=0o700)
        return {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "HERMES_HOME": str(hermes_home),
            "TMPDIR": str(temporary),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_CONFIG_FILE": os.devnull,
        }

    def _compat_site(self, root: Path) -> tuple[Path, Path, str]:
        source = Path(sysconfig.get_paths()["purelib"]).resolve()
        version = importlib.metadata.version("mcp")
        self.assertTrue(
            version.startswith("1."),
            f"the test-runner MCP 1.x compatibility package is required, got {version}",
        )
        overlay = root / "mcp-v1-compat"
        overlay.mkdir(mode=0o700)
        for distribution, package in (
            ("mcp", "mcp"),
            ("httpx-sse", "httpx_sse"),
            ("pydantic-settings", "pydantic_settings"),
        ):
            package_path = source / package
            self.assertTrue(
                package_path.is_dir(), f"compatibility package is missing: {package}"
            )
            metadata_name = distribution.lower().replace("_", "-") + "-"
            metadata_paths = [
                path
                for path in source.glob("*.dist-info")
                if path.name.lower().replace("_", "-").startswith(metadata_name)
            ]
            self.assertEqual(
                len(metadata_paths),
                1,
                f"expected one installed {distribution} metadata directory",
            )
            (overlay / package).symlink_to(package_path, target_is_directory=True)
            (overlay / metadata_paths[0].name).symlink_to(
                metadata_paths[0], target_is_directory=True
            )
        return overlay, source, version

    def _stage_wheel(self, version: str, root: Path) -> Path:
        source = (
            Path(WHEELS)
            / f"v{version}"
            / f"palimpsest_memory-{version}-py3-none-any.whl"
        )
        self.assertTrue(source.is_file(), f"offline wheel is missing for {version}")
        payload = source.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        self.assertEqual(
            digest, self.wheel_pins[version], f"released wheel digest mismatch for {version}"
        )

        # Install only the exact hashed bytes, from an owner-private exclusive stage.
        stage_dir = root / "wheel-stage"
        stage_dir.mkdir(mode=0o700, exist_ok=True)
        self.assertEqual(
            stage_dir.stat().st_mode & 0o077, 0, "wheel stage must be owner-private"
        )
        staged = stage_dir / source.name
        fd = os.open(
            staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        self.assertEqual(
            staged.stat().st_mode & 0o077, 0, "staged wheel must be owner-private"
        )
        self.assertEqual(
            hashlib.sha256(staged.read_bytes()).hexdigest(),
            digest,
            "staged wheel bytes differ from the checked release bytes",
        )
        return staged

    def _new_runtime(self, root: Path, env: dict[str, str]) -> tuple[Path, Path, Path]:
        prefix = root / "release-runtime"
        self._run(
            [sys.executable, "-I", "-m", "venv", "--without-pip", prefix],
            cwd=root,
            env=env,
        )
        python = prefix / "bin" / "python"
        site = (
            prefix
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        self.assertTrue(python.is_file())
        self.assertTrue(site.is_dir())
        return prefix, python, site

    def _install(
        self,
        python: Path,
        wheel: Path,
        root: Path,
        env: dict[str, str],
        *,
        upgrade: bool,
    ) -> None:
        command = [
            sys.executable,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "--python",
            str(python),
            "install",
            "--no-index",
            "--no-deps",
            "--no-cache-dir",
        ]
        if upgrade:
            command.append("--upgrade")
        command.append(str(wheel))
        self._run(command, cwd=root, env=env)

    def _verify_installed(
        self, python: Path, site: Path, expected: str, root: Path, env: dict[str, str]
    ) -> dict:
        probe = r"""
import importlib.metadata
import importlib.util
import json
from pathlib import Path
import sys
site = Path(sys.argv[1]).resolve()
expected = sys.argv[2]
version = importlib.metadata.version("palimpsest-memory")
import palimpsest
if version != expected or not Path(palimpsest.__file__).resolve().is_relative_to(site):
    raise SystemExit(f"wrong installed package/version: {version} {palimpsest.__file__}")
paths = {name: importlib.util.find_spec(name).origin for name in
         ("integrations.hermes.admission", "integrations.hermes.authority",
          "integrations.hermes.authority_store")}
if any(not path or not Path(path).resolve().is_relative_to(site) for path in paths.values()):
    raise SystemExit(f"Hermes integration is not from the installed wheel: {paths}")
print(json.dumps({"version": version, "prefix": sys.prefix,
                  "palimpsest": str(Path(palimpsest.__file__).resolve()),
                  "integrations": paths}, sort_keys=True))
"""
        result = self._run(
            [python, "-I", "-B", "-c", probe, site, expected], cwd=root, env=env
        )
        return json.loads(result.stdout.strip())

    def _prepare_host_from_wheel(
        self,
        python: Path,
        root: Path,
        env: dict[str, str],
        host: Path,
        *,
        already_prepared: bool,
    ) -> dict:
        script = r"""
import json
from pathlib import Path
import sys
from integrations.hermes.admission import prepare_admission_host
print(json.dumps(prepare_admission_host(Path(sys.argv[1]), check=sys.argv[2] == "check",
                                        relay=sys.argv[3] == "1")))
"""
        operation = "check" if already_prepared else "apply"
        result = self._run(
            [python, "-I", "-B", "-c", script, host, operation, RELAY_MODE],
            cwd=root,
            env=env,
        )
        receipt = json.loads(result.stdout.strip())
        self.assertIs(receipt.get("relay", False), RELAY_MODE == "1")
        return receipt

    def _archived_host(self, root: Path, env: dict[str, str]) -> Path:
        source = Path(HERMES_SOURCE).resolve()
        host = root / "hermes-host"
        host.mkdir(mode=0o700)
        archived = subprocess.run(
            ["git", "-C", str(source), "archive", HOST_COMMIT],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            env=env,
        )
        self.assertEqual(
            archived.returncode, 0, archived.stderr.decode(errors="replace")[-3000:]
        )
        extracted = subprocess.run(
            ["tar", "-x", "-C", str(host)],
            input=archived.stdout,
            capture_output=True,
            check=False,
            env=env,
        )
        self.assertEqual(
            extracted.returncode, 0, extracted.stderr.decode(errors="replace")[-3000:]
        )

        def fixture_git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                ["git", "-C", str(host), *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )

        initialized = fixture_git("init", "-q")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        added = fixture_git("add", "-A", "-f")
        self.assertEqual(added.returncode, 0, added.stderr)
        committed = fixture_git(
            "-c",
            "user.name=Palimpsest test fixture",
            "-c",
            "user.email=palimpsest-test-fixture@example.invalid",
            "commit",
            "-qm",
            "archived Hermes test fixture",
        )
        self.assertEqual(committed.returncode, 0, committed.stderr)
        tree = fixture_git("rev-parse", "HEAD^{tree}")
        self.assertEqual(tree.returncode, 0, tree.stderr)
        self.assertEqual(
            tree.stdout.strip(),
            HOST_TREE,
            "archive did not reproduce the pinned tracked tree",
        )
        status = fixture_git("status", "--porcelain=v1", "--untracked-files=all")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(
            status.stdout,
            "",
            "the disposable host must be clean before patch preparation",
        )
        return host

    def _acceptance_environment(self, site: Path, host: Path, expected: str, root: Path):
        process_root = root / f"process-{expected}-{len(list(root.glob('process-*')))}"
        process_root.mkdir(mode=0o700)
        env = self._environment(process_root)
        compat_site, compat_source, compat_mcp = self._compat_site(process_root)
        env.update(
            {
                "PALIMPSEST_ADMISSION_HOST": str(host),
                "PALIMPSEST_ADMISSION_WHEEL_SITE": str(site),
                "PALIMPSEST_ADMISSION_COMPAT_SITE": str(compat_site),
                "PALIMPSEST_ADMISSION_COMPAT_SOURCE": str(compat_source),
                "PALIMPSEST_ADMISSION_COMPAT_MCP_VERSION": compat_mcp,
                "PALIMPSEST_ADMISSION_SITE": str(Path(HOST_SITE).resolve()),
                "PALIMPSEST_ADMISSION_TEST_ROOT": str(ROOT),
                "PALIMPSEST_ADMISSION_RELAY": RELAY_MODE,
                "PALIMPSEST_ADMISSION_HOST_COMMIT": HOST_COMMIT,
                "PALIMPSEST_ADMISSION_EXPECTED_CONTEXT_BINDING": str(
                    int(HOST_COMMIT == CONTEXT_BOUND_DISPATCH_COMMIT)
                ),
                "PALIMPSEST_ADMISSION_EXPECTED_RELAY_CASE_IDS": json.dumps(
                    LEGACY_RELAY_CASE_IDS
                    if RELAY_MODE == "1"
                    and HOST_COMMIT != CONTEXT_BOUND_DISPATCH_COMMIT
                    else ()
                ),
                "PALIMPSEST_ADMISSION_EXPECTED_VERSION": expected,
                "PALIMPSEST_ADMISSION_EXPECTED_CASE_IDS": json.dumps(
                    expected_admission_ids(expected)
                ),
                "PALIMPSEST_ADMISSION_EXPECTED_RESTART_CASE_IDS": json.dumps(
                    EXPECTED_RESTART_CASE_IDS
                ),
            }
        )
        return process_root, env

    def _run_acceptance(
        self, python: Path, site: Path, host: Path, expected: str, root: Path, role: str
    ) -> dict:
        process_root, env = self._acceptance_environment(site, host, expected, root)
        result = self._run(
            [python, "-I", "-B", "-c", _RUN_ACCEPTANCE],
            cwd=process_root,
            env=env,
            timeout=600,
        )
        output = result.stdout + result.stderr
        lines = [
            line
            for line in output.splitlines()
            if line.startswith("PALIMPSEST_ADMISSION_RESULT=")
        ]
        self.assertEqual(len(lines), 1, output[-6000:])
        summary = json.loads(lines[0].split("=", 1)[1])
        self.assertEqual(summary["host_commit"], HOST_COMMIT)
        self.assertEqual(
            summary["dispatch_context_binding"],
            HOST_COMMIT == CONTEXT_BOUND_DISPATCH_COMMIT,
        )
        patch_paths = summary["patch_paths"]
        current_pin = HOST_COMMIT == CONTEXT_BOUND_DISPATCH_COMMIT
        relay = RELAY_MODE == "1"
        self.assertEqual(
            {name: len(paths) for name, paths in patch_paths.items()},
            {
                "direct_turn": 5,
                "queued_local_submission": 5 if current_pin else 0,
                "relayed_login": 7 if relay else 0,
                "dashboard_ticket_queue": 7 if current_pin and relay else 0,
            },
        )
        self.assertEqual(summary["version"], expected)
        self.assertTrue(summary["mcp_version"].startswith("1."), summary)
        self.assertEqual(
            summary["mcp_source"], str(Path(sysconfig.get_paths()["purelib"]).resolve())
        )
        required_ids = list(expected_admission_ids(expected))
        self.assertEqual(summary["case_ids"], required_ids)
        self.assertEqual(summary["success_ids"], required_ids)
        self.assertEqual(summary["failure_ids"], [])
        self.assertEqual(summary["error_ids"], [])
        self.assertEqual(summary["skip_ids"], [])
        self.assertTrue(summary["same_count_replacement_mutation_detected"], summary)
        self.assertTrue(summary["extra_field_mutation_detected"], summary)
        self.assertTrue(summary["authority_traffic_mutation_detected"], summary)
        self.assertEqual(summary["tests_run"], len(required_ids))
        self.assertEqual(summary["restart_case_ids"], list(EXPECTED_RESTART_CASE_IDS), summary)
        self.assertEqual(summary["restart_success_ids"], list(EXPECTED_RESTART_CASE_IDS), summary)
        self.assertEqual(summary["restart_tests_run"], len(EXPECTED_RESTART_CASE_IDS), summary)
        self.assertEqual(
            (
                summary["restart_failures"],
                summary["restart_errors"],
                summary["restart_skips"],
                summary["restart_expected_failures"],
                summary["restart_unexpected_successes"],
            ),
            (0, 0, 0, 0, 0),
            summary,
        )
        self.assertEqual(summary["restart_failure_ids"], [], summary)
        self.assertEqual(summary["restart_error_ids"], [], summary)
        self.assertEqual(summary["restart_skip_ids"], [], summary)
        restart_report = summary["restart_report"]
        self.assertIsInstance(restart_report, dict, summary)
        self.assertEqual(restart_report["host_commit"], HOST_COMMIT, summary)
        self.assertEqual(restart_report["wheel_version"], expected, summary)
        check_restart_transport(restart_report, HOST_COMMIT, relay)
        for evidence in (
            "same_persisted_witness",
            "fresh_status",
            "valid_phases_read_only",
            "stale_grant_refused_without_recreation",
            "revoked_grant_remains_absent",
            "preexisting_witness_survived_refusals",
        ):
            self.assertIs(restart_report[evidence], True, summary)
        self.assertEqual(
            restart_report["authority"],
            "real loopback MCP HTTP; in-memory OpenSearchFixture backend",
            summary,
        )
        self.assertNotEqual(
            restart_report["fresh_host_processes"][0],
            restart_report["fresh_host_processes"][1],
            summary,
        )
        if RELAY_MODE == "1" and HOST_COMMIT != CONTEXT_BOUND_DISPATCH_COMMIT:
            relay_matrix = summary["relay_matrix"]
            self.assertIsInstance(relay_matrix, dict, summary)
            self.assertEqual(
                relay_matrix["case_ids"], list(LEGACY_RELAY_CASE_IDS), summary
            )
            self.assertEqual(
                relay_matrix["success_ids"], list(LEGACY_RELAY_CASE_IDS), summary
            )
            self.assertEqual(relay_matrix["failure_ids"], [], summary)
            self.assertEqual(relay_matrix["error_ids"], [], summary)
            self.assertEqual(relay_matrix["skip_ids"], [], summary)
            self.assertEqual(relay_matrix["return_code"], 0, summary)
            self.assertTrue(summary["relay_matrix_exact_and_green"], summary)
        else:
            self.assertIsNone(summary["relay_matrix"], summary)
        self.assertEqual(
            (
                summary["failures"],
                summary["errors"],
                summary["skips"],
                summary["expected_failures"],
                summary["unexpected_successes"],
            ),
            (0, 0, 0, 0, 0),
        )
        print(
            f"installed-wheel acceptance {expected} on {HOST_COMMIT[:12]} ({role}, relay={RELAY_MODE}): "
            f"GREEN; {summary['tests_run']} exact unittest IDs passed, 0 failures/errors/skips; "
            f"context-bound dispatch={summary['dispatch_context_binding']}; patch paths direct/queued/relay/dashboard="
            f"{len(patch_paths['direct_turn'])}/{len(patch_paths['queued_local_submission'])}/"
            f"{len(patch_paths['relayed_login'])}/{len(patch_paths['dashboard_ticket_queue'])}; MCP "
            f"{summary['mcp_version']} from {summary['mcp_source']}"
        )
        if summary["relay_matrix"] is not None:
            print(
                f"  relay matrix: {len(summary['relay_matrix']['success_ids'])} exact pytest IDs "
                "passed, 0 failures/errors/skips"
            )
        print("  successful case IDs: " + ", ".join(summary["success_ids"]))
        print(
            "  separate restart case IDs: " + ", ".join(summary["restart_success_ids"])
            + f" ({summary['restart_tests_run']} passed; 0 failures/errors/skips)"
        )
        return summary

    def _prepare_and_test(self, root: Path, versions: tuple[str, ...]) -> list[dict]:
        self.assertIn(RELAY_MODE, ("0", "1"))
        env = self._environment(root)
        prefix, python, site = self._new_runtime(root, env)
        host = None
        summaries = []
        for index, version in enumerate(versions):
            wheel = self._stage_wheel(version, root)
            self._install(python, wheel, root, env, upgrade=index > 0)
            installed = self._verify_installed(python, site, version, root, env)
            self.assertEqual(installed["version"], version)
            self.assertEqual(Path(installed["prefix"]).resolve(), prefix.resolve())
            if host is None:
                host = self._archived_host(root, env)
                before = self._prepare_host_from_wheel(
                    python, root, env, host, already_prepared=True
                )
                self.assertFalse(before.get("already_prepared"), before)
                self.assertEqual(before.get("base"), HOST_COMMIT)
                applied = self._prepare_host_from_wheel(
                    python, root, env, host, already_prepared=False
                )
                self.assertTrue(applied.get("applied"), applied)
                self.assertEqual(applied.get("base"), HOST_COMMIT)
                prepared = self._prepare_host_from_wheel(
                    python, root, env, host, already_prepared=True
                )
                self.assertTrue(prepared.get("already_prepared"), prepared)
            else:
                prepared = self._prepare_host_from_wheel(
                    python, root, env, host, already_prepared=True
                )
                self.assertTrue(prepared.get("already_prepared"), prepared)
                self.assertEqual(prepared.get("base"), HOST_COMMIT)
            if len(versions) == 1:
                role = "clean install"
            else:
                role = "after upgrade" if index else "pre-upgrade baseline"
            summaries.append(
                self._run_acceptance(python, site, host, version, root, role)
            )
        self.assertIsNotNone(host)
        return summaries

    def test_clean_0220_installed_wheel_direct_turn_lifecycle(self):
        with self._scratch("palimpsest-installed-hermes-clean-") as temporary:
            root = Path(temporary).resolve()
            summaries = self._prepare_and_test(root, ("0.22.0",))
        self.assertEqual(len(summaries), 1)

    def test_0210_to_0220_actual_offline_upgrade_then_fresh_process(self):
        with self._scratch("palimpsest-installed-hermes-upgrade-") as temporary:
            root = Path(temporary).resolve()
            summaries = self._prepare_and_test(root, VERSIONS)
        self.assertEqual([summary["version"] for summary in summaries], list(VERSIONS))


if __name__ == "__main__":
    unittest.main()
