import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

from scripts.release_capability_manifest import (
    MAX_EVIDENCE_BYTES,
    ROOT,
    build_manifest,
    main,
)

SOURCE = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
IMAGE = "sha256:" + "b" * 64


def evidence(**overrides):
    value = {
        "source": {"commit": SOURCE, "image_digest": IMAGE},
        "code": {
            "sqlite": {"paths": ["palimpsest/store.py"]},
            "opensearch": {"paths": ["palimpsest/domains/vectors/native_search_backends.py"]},
        },
        "build_defaults": {"providers": {"sqlite": True, "opensearch": False}},
        "production_config": {"providers": {"sqlite": True, "opensearch": True}},
        "acceptance_receipt": None,
        "activation_receipt": None,
    }
    value.update(overrides)
    return value


class ReleaseCapabilityManifestTests(unittest.TestCase):
    def test_manifest_separates_code_acceptance_and_activation_and_reports_config_drift(self):
        report = build_manifest(evidence())
        self.assertEqual(report["version"], "release-capability-v1")
        os = report["capabilities"]["opensearch"]
        self.assertEqual(os["code_availability"]["status"], "available")
        self.assertEqual(os["acceptance"]["status"], "unknown")
        self.assertEqual(os["production_activation"]["status"], "unknown")
        self.assertTrue(os["production_differs_from_build_default"])

    def test_disabled_provider_is_explicit_without_acceptance_or_activation_claim(self):
        config = {"providers": {"sqlite": True, "opensearch": False}}
        data = evidence(production_config=config, activation_receipt={"receipt_id": "deploy-2", "source_commit": SOURCE, "image_digest": IMAGE, "config": config, "observed": True})
        report = build_manifest(data)
        row = report["capabilities"]["opensearch"]
        self.assertEqual(row["production_activation"]["status"], "disabled")
        self.assertEqual(row["acceptance"]["status"], "unknown")

    def test_acceptance_requires_exact_source_and_image_receipt_binding(self):
        data = evidence(acceptance_receipt={"receipt_id": "run-1", "source_commit": SOURCE,
                                           "image_digest": IMAGE, "passed": True, "live": True, "capabilities": ["opensearch"]})
        self.assertEqual(build_manifest(data)["capabilities"]["opensearch"]["acceptance"]["status"], "exercised")
        data["acceptance_receipt"]["image_digest"] = "sha256:" + "c" * 64
        self.assertEqual(build_manifest(data)["capabilities"]["opensearch"]["acceptance"]["status"], "unknown")

    def test_production_activation_requires_receipt_bound_to_exact_config_and_image(self):
        config = evidence()["production_config"]
        data = evidence(activation_receipt={"receipt_id": "deploy-1", "source_commit": SOURCE,
                    "image_digest": IMAGE, "config": config, "observed": True})
        self.assertEqual(build_manifest(data)["capabilities"]["opensearch"]["production_activation"]["status"], "active")
        data["activation_receipt"]["config"] = {"providers": {"sqlite": True, "opensearch": False}}
        self.assertEqual(build_manifest(data)["capabilities"]["opensearch"]["production_activation"]["status"], "unknown")
        data["activation_receipt"]["config"] = config
        data["activation_receipt"]["image_digest"] = "sha256:" + "c" * 64
        self.assertEqual(build_manifest(data)["capabilities"]["opensearch"]["production_activation"]["status"], "unknown")

    def test_mismatched_source_keeps_code_availability_unknown(self):
        data = evidence()
        data["source"]["commit"] = "a" * 40
        row = build_manifest(data)["capabilities"]["opensearch"]
        self.assertEqual(row["code_availability"]["status"], "unknown")

    def test_missing_code_path_is_not_shipped(self):
        data = evidence(code={"opensearch": {"paths": ["does/not/exist.py"]}})
        row = build_manifest(data)["capabilities"]["opensearch"]
        self.assertEqual(row["code_availability"]["status"], "unavailable")

    def test_invalid_source_and_image_identifiers_never_create_positive_receipt_claims(self):
        config = {"providers": {"sqlite": True, "opensearch": False}}
        invalid_pairs = [(None, None), (None, IMAGE), ("garbage", IMAGE), (SOURCE, "garbage"), ("garbage", "garbage")]
        for commit, image in invalid_pairs:
            with self.subTest(commit=commit, image=image):
                receipt_fields = {"source_commit": commit, "image_digest": image}
                data = evidence(source={"commit": commit, "image_digest": image},
                    production_config=config,
                    acceptance_receipt={"receipt_id": "run-invalid", **receipt_fields,
                        "passed": True, "live": True, "capabilities": ["opensearch"]},
                    activation_receipt={"receipt_id": "deploy-invalid", **receipt_fields,
                        "config": config, "observed": True})
                row = build_manifest(data)["capabilities"]["opensearch"]
                self.assertEqual(row["acceptance"]["status"], "unknown")
                self.assertEqual(row["production_activation"]["status"], "unknown")

    def test_missing_source_fields_cannot_bind_acceptance_or_disabled_activation(self):
        config = {"providers": {"sqlite": True, "opensearch": False}}
        data = evidence(source={}, production_config=config,
            acceptance_receipt={"receipt_id": "run-missing", "passed": True, "live": True, "capabilities": ["opensearch"]},
            activation_receipt={"receipt_id": "deploy-missing", "config": config, "observed": True})
        row = build_manifest(data)["capabilities"]["opensearch"]
        self.assertEqual(row["acceptance"]["status"], "unknown")
        self.assertEqual(row["production_activation"]["status"], "unknown")

    def test_code_availability_ignores_untracked_worktree_files(self):
        with tempfile.NamedTemporaryFile(
            dir=ROOT / "tests", prefix="untracked_capability_fixture_", suffix=".py",
            mode="w", encoding="utf-8", delete=False,
        ) as handle:
            handle.write("# owned untracked fixture\n")
            untracked = Path(handle.name)
        try:
            relative_path = untracked.relative_to(ROOT).as_posix()
            report = build_manifest(evidence(code={
                "local-only": {"paths": [relative_path]}
            }))
            row = report["capabilities"]["local-only"]
            self.assertEqual(row["code_availability"]["status"], "unavailable")
        finally:
            untracked.unlink(missing_ok=True)

    def test_cli_rejects_oversized_invalid_utf8_and_malformed_schema(self):
        bad_inputs = [
            json.dumps(evidence(production_config={"providers": {"\ud800": True}})).encode("utf-8"),
            json.dumps(evidence(code={"bad": {"paths": ["tests/\ud800.py"]}})).encode("utf-8"),
            b" " * (MAX_EVIDENCE_BYTES + 1),
            b"\xff",
            b"[]",
            b'{"code": []}',
            b"[" * 33 + b"0" + b"]" * 33,
            b'{"source": {}, "source": {}}',
        ]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for index, payload in enumerate(bad_inputs):
                with self.subTest(index=index):
                    input_path, output_path = root / f"bad-{index}.json", root / f"out-{index}.json"
                    input_path.write_bytes(payload)
                    with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
                        main(["--evidence", str(input_path), "--output", str(output_path)])
                    self.assertEqual(caught.exception.code, 2)
                    self.assertFalse(output_path.exists())

    def test_cli_rejects_wrong_provider_boolean_shapes(self):
        data = evidence(production_config={"providers": {"opensearch": "enabled"}})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path, output_path = root / "bad.json", root / "out.json"
            input_path.write_text(json.dumps(data), encoding="utf-8")
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
                main(["--evidence", str(input_path), "--output", str(output_path)])
            self.assertEqual(caught.exception.code, 2)
            self.assertFalse(output_path.exists())

    def test_cli_generates_versioned_json(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path, output_path = root / "in.json", root / "out.json"
            input_path.write_text(json.dumps(evidence()), encoding="utf-8")
            self.assertEqual(main(["--evidence", str(input_path), "--output", str(output_path)]), 0)
            self.assertEqual(json.loads(output_path.read_text())["version"], "release-capability-v1")
