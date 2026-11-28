"""Disposable real authenticated registration fixture; synthetic data only."""

import json
import subprocess
import sys

from tests import test_repository_registration_http as fixtures


def main():
    fixture = fixtures.RegistrationHTTPTests()
    fixture.setUp()
    try:
        print(
            json.dumps(
                {
                    "origin": fixture.origin,
                    "code": fixture.viewer.code,
                    "admin_code": fixture.viewer.admin_code,
                    "revision": fixture.revision,
                }
            ),
            flush=True,
        )
        for line in sys.stdin:
            command = line.strip()
            if command == "stop":
                break
            if command == "advance":
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(fixture.repo),
                        "-c",
                        "user.name=Fixture",
                        "-c",
                        "user.email=fixture@example.invalid",
                        "commit",
                        "--allow-empty",
                        "-qm",
                        "new head",
                    ],
                    check=True,
                )
                print(json.dumps({"advanced": True}), flush=True)
            elif command == "audit":
                result = fixture.backend._call(
                    "audit_list", {"operation": "code_repository_register"}
                )
                print(json.dumps({"audits": len(result["results"])}), flush=True)
            elif command == "revoke":
                with fixture.viewer.lock:
                    fixture.viewer.admin_sessions.clear()
                print(json.dumps({"revoked": True}), flush=True)
            else:
                raise ValueError("unknown fixture control")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
