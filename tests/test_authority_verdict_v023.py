"""A successful second scope must never mask a failed first scope."""

import unittest
from unittest.mock import patch

from scripts import authority_upgrade_rehearsal as runner


def client():
    details = {
        "health_read": {}, "health_write": {}, "cognition_identity": True,
        "browse": {"returned": 0}, "search_hybrid": {"results": 0},
        "remember": {"revision": 1}, "inspect": {"revision": 1},
        "search_finds_new": {"found": True}, "search_hides_forgotten": {"hidden": True},
        "retention_only_retained": {"id": "item", "retained": True},
        "retention_only_forgotten": {"id": "item", "retained": False},
        "candidate_propose_and_list": {"captured": True, "listed": 1},
        "forget": {"keys": ["id"]}, "inspect_after_forget_refused": {"refused": "AuthorityClientError"},
    }
    return {name: {"ok": True, "detail": detail} for name, detail in details.items()}


def phase():
    return dict(default=client(), profile=client(), default_old_client=client(), profile_old_client=client(),
                default_smoke={"rc": 0}, profile_smoke={"rc": 0}, restored_documents_unchanged=True,
                structure_unchanged_vs_after_old_init=True)


class Verdict(unittest.TestCase):
    def test_both_scopes_and_cross_client_are_required(self):
        self.assertTrue(runner.phase_passed("new", phase()))
        for key in ("default", "profile", "default_old_client", "profile_old_client"):
            for bad in ({}, {"fatal": "unavailable"}, dict(client(), inspect={"ok": False})):
                with self.subTest(key=key, bad=bad):
                    self.assertFalse(runner.phase_passed("new", dict(phase(), **{key: bad})))

    def test_successful_rpc_is_not_the_result(self):
        for step, detail in (("search_finds_new", {"found": False}), ("search_hides_forgotten", {"hidden": 1}),
                             ("cognition_identity", False), ("candidate_propose_and_list", {"captured": True, "listed": 0}),
                             ("retention_only_forgotten", {"id": "other", "retained": False}),
                             ("retention_only_retained", {"id": "item", "retained": False})):
            case = phase()
            case["default"][step]["detail"] = detail
            with self.subTest(step=step):
                self.assertFalse(runner.phase_passed("new", case))

    def test_smoke_and_structure_fail_closed(self):
        for key, value in (("profile_smoke", {"rc": 1}), ("default_smoke", {"rc": False}),
                           ("restored_documents_unchanged", False), ("structure_unchanged_vs_after_old_init", False)):
            self.assertFalse(runner.phase_passed("new", dict(phase(), **{key: value})))

    def test_legacy_refusal_cannot_mask_another_failed_check(self):
        case = phase()
        for scope in ("default", "profile"):
            for suffix in ("retained", "forgotten"):
                case[scope]["retention_only_" + suffix] = {"ok": False, "detail": "AuthorityClientError: refused"}
        for label in ("old1", "old2"):
            self.assertTrue(runner.phase_passed(label, case))
            self.assertFalse(runner.phase_passed(label, dict(case, default={"fatal": "failed"})))
        case["default"]["retention_only_retained"]["detail"] = "KeyError: no record"
        self.assertFalse(runner.phase_passed("old1", case))

    def test_nonzero_client_exit_disqualifies_valid_json(self):
        with patch.object(runner.subprocess, "run", return_value=runner.subprocess.CompletedProcess([], 1, "{}", "")):
            scope = runner.SCOPES["profile"]
            self.assertIn("fatal", runner.client_ops(runner.Path("."), scope, {scope["workspace"]: {}}, "tag", []))
