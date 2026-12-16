"""Exercise the Dockerfile's notice staging without a Docker daemon or network."""

import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
STAGING = "/out/notices/"
RUNTIME = "/usr/share/doc/glab/third-party/"


def notice_staging_command(dockerfile):
    instructions = dockerfile.replace("\\\n", " ").splitlines()
    builder = [line for line in instructions[:next(
        i for i, line in enumerate(instructions) if line.startswith("FROM python:")
    )] if line.startswith("RUN ") and STAGING.rstrip("/") in line]
    if len(builder) != 1:
        raise AssertionError("expected one builder RUN to stage third-party glab notices")
    return builder[0].removeprefix("RUN ")


@unittest.skipUnless(os.name == "posix", "the image builder uses a POSIX shell")
class GlabNoticesTests(unittest.TestCase):
    def test_stages_only_regular_notice_files_with_original_bytes_and_paths(self):
        command = notice_staging_command(DOCKERFILE.read_text(encoding="utf-8"))
        expected = {
            "github.com/spf13/pflag/LICENSE": b"BSD binary terms\n",
            "go.yaml.in/yaml/v3/LICENSE": b"Apache terms\n",
            "go.yaml.in/yaml/v3/NOTICE": b"Canonical attribution\r\n",
            "go.yaml.in/yaml/v2/LICENSE.libyaml": b"LibYAML terms\n",
            "example.org/space here/third_party/NOTICE.txt": b"Nested attribution\n",
            "example.org/space here/third_party/LICENSE-MIT": b"Nested license\n",
            "example.org/other/LICENSE.md": b"Markdown license\n",
            "example.org/other/LICENSE.txt": b"Plain text license\n",
            "example.org/other/AUTHORS": b"Authors\n",
            "example.org/other/COPYING": b"Copying terms\n",
            "example.org/other/PATENTS": b"Patent grant\n",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            vendor = source / "vendor"
            staging = root / "out" / "notices"
            for path, payload in expected.items():
                target = vendor / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                target.chmod(0o755)
            unsafe = {
                "modules.txt": b"not a notice\n",
                "github.com/spf13/pflag/flag.go": b"package pflag\n",
                "github.com/spf13/pflag/LICENSE.go": b"package pflag\n",
                "go.yaml.in/yaml/v3/NOTICE.pem": b"not a notice\n",
            }
            for path, payload in unsafe.items():
                (vendor / path).write_bytes(payload)
            (source / "LICENSE").write_bytes(b"upstream project license\n")
            (vendor / "LICENSE").symlink_to(source / "LICENSE")
            (vendor / "off-tree").symlink_to(vendor / "github.com", target_is_directory=True)
            subprocess.run(
                ["sh", "-ec", command.replace(STAGING.rstrip("/"), "${GLAB_TEST_NOTICE_DIR}")],
                cwd=source, check=True, env={**os.environ, "GLAB_TEST_NOTICE_DIR": str(staging)},
                umask=0o077,
            )
            entries = list(staging.rglob("*"))
            self.assertFalse(any(path.is_symlink() for path in entries))
            for path in [staging, *entries]:
                if path.is_dir():
                    self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            files = {path.relative_to(staging).as_posix(): path for path in entries if not path.is_dir()}
            self.assertEqual(set(files), set(expected))
            for name, path in files.items():
                with self.subTest(name=name):
                    self.assertEqual(path.read_bytes(), expected[name])
                    self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_runtime_copies_only_staged_notices_binary_and_root_license(self):
        instructions = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ").splitlines()
        copies = [tuple(shlex.split(line)[2:]) for line in instructions
                  if line.startswith("COPY --from=glab-build ")]
        self.assertCountEqual(copies, [
            ("/out/glab", "/usr/local/bin/glab"),
            ("/src/LICENSE", "/usr/share/doc/glab/copyright"),
            (STAGING, RUNTIME),
        ])
