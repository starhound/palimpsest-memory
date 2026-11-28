"""Print non-secret build labels derived from the current Git source tree."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    sys.path.insert(0, str(ROOT))
    from palimpsest.deployment_plan import ManifestError, source_identity

    try:
        clean = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--",
                "palimpsest",
                "adapters",
                "contracts",
                "evaluation",
                "pyproject.toml",
                "README.md",
                "LICENSE",
                "Dockerfile",
                ".dockerignore",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
        if clean.returncode or clean.stdout:
            raise ManifestError("source or Docker build context is dirty")
        identity = source_identity(ROOT)
    except ManifestError as exc:
        raise SystemExit(f"release identity unavailable: {exc}") from exc
    print(
        json.dumps(
            {
                "version": "release-image-identity-v1",
                **identity,
                "docker_build_args": {
                    "PALIMPSEST_SOURCE_COMMIT": identity["source_commit"],
                    "PALIMPSEST_PACKAGE_VERSION": identity["package_version"],
                    "PALIMPSEST_SCHEMA_FINGERPRINT": identity["schema_fingerprint"],
                    "PALIMPSEST_SURFACE_FINGERPRINT": identity["surface_fingerprint"],
                },
                "execution": "identity_only",
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
