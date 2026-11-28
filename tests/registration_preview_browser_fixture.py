"""Disposable actual HTTP/viewer fixture; no production credentials or records."""

import json
import sys

from tests import test_local_ui_registration_preview as fixtures


def main():
    fixture = fixtures.RegistrationPreviewTests()
    fixture.setUp()
    try:
        print(
            json.dumps(
                {
                    "origin": fixture.origin,
                    "code": fixture.viewer.code,
                    "admin_code": fixture.viewer.admin_code,
                }
            ),
            flush=True,
        )
        for line in sys.stdin:
            if line.strip() == "stop":
                break
            raise ValueError("unknown fixture control")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    main()
