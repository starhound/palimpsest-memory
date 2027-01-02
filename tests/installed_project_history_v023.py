"""Explicit forward-only installed Hermes replay. Never run the released upgrade matrix."""

import argparse
import os
import re
from pathlib import Path

from tests import test_installed_hermes_admission_v023 as admission

VERSION = "0.23.0"
PROGRAM = (
    admission._INSTALLED_BOOTSTRAP
    + r"""
from tests.hermes_project_history_acceptance import Probe
result = unittest.TextTestRunner().run(Probe('test_project'))
audit('after history')
if not result.wasSuccessful() or result.skipped or result.testsRun != 1:
    raise SystemExit(1)
"""
)


class Candidate(admission.InstalledHermesAdmission):
    def _run_acceptance(self, python, site, host, expected, root, role):
        process_root, env = self._acceptance_environment(site, host, expected, root)
        run = self._run([python, "-I", "-B", "-c", PROGRAM], cwd=process_root, env=env)
        print(run.stdout.strip())
        return {"version": expected, "host": admission.HOST_COMMIT}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--admission",
        action="store_true",
        help="run the installed admission and restart matrix instead of project history",
    )
    args = parser.parse_args()
    digest = os.environ.get("PALIMPSEST_HISTORY_SHA256", "")
    if not re.fullmatch("[a-f0-9]{64}", digest) or not all(
        (
            admission.HERMES_SOURCE,
            admission.HOST_SITE,
            admission.WHEELS,
            admission.SCRATCH,
        )
    ):
        raise SystemExit(
            "Require candidate SHA256, pinned source, dependency site, offline wheels and TMPDIR"
        )
    case = admission.InstalledHermesAdmission() if args.admission else Candidate()
    case.wheel_pins = {VERSION: digest}
    with case._scratch("history-") as tmp:
        (summary,) = case._prepare_and_test(Path(tmp), (VERSION,))
        if args.admission:
            child = summary["restart_report"]["relay_child"]
            print(
                "Restart verified: four direct children; additional transport:",
                child["transport"] if child else "none",
            )
    print("Verified", VERSION, digest, admission.HOST_COMMIT)


if __name__ == "__main__":
    main()
