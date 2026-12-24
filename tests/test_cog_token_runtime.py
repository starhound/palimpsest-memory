"""Managed MiniLM runtime, pinned model location and safe staged index activation.

Offline tests (no numpy/onnxruntime/weights needed) always run.  The real tests
reuse an already verified local fixture and download nothing; they skip, with the
reason recorded, when it is absent:

    COG_TOKEN_FIXTURE_DEPS   site-packages holding numpy/onnxruntime/tokenizers
    COG_TOKEN_FIXTURE_MODEL  directory with the pinned model.onnx + tokenizer.json

(defaults: ~/.local/share/palimpsest-cogtoken/{env/lib/python3.X/site-packages,model}).
Set COG_TOKEN_REQUIRE_REAL=1 to turn a missing fixture into a failure.
"""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from palimpsest import cog_token as ct

SCOPE = ("ns", "ws", "owner")
HOME = Path.home() / ".local/share/palimpsest-cogtoken"
FIX_MODEL = Path(os.environ.get("COG_TOKEN_FIXTURE_MODEL", HOME / "model"))
FIX_DEPS = Path(os.environ.get(
    "COG_TOKEN_FIXTURE_DEPS",
    HOME / f"env/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"))
DOCS = [
    {"id": "fox", "revision": "r1", "content": "The quick brown fox jumps over the lazy dog."},
    {"id": "budget", "revision": "r1", "content": "Quarterly revenue forecast and budget planning meeting notes."},
    {"id": "k8s", "revision": "r1", "content": "Kubernetes cluster upgrade and node drain procedure."},
]


def fixture_missing() -> str | None:
    for name, hexsum in (("model.onnx", ct.MINILM_MODEL_SHA256), ("tokenizer.json", ct.MINILM_TOKENIZER_SHA256)):
        path = FIX_MODEL / name
        if not path.is_file() or ct._sha256_file(str(path)) != hexsum:
            return f"verified local {name} fixture not found under {FIX_MODEL}"
    if not FIX_DEPS.is_dir():
        return f"runtime fixture not found: {FIX_DEPS}"
    return None


def copy_fetch(corrupt: bool = False, calls: list | None = None):
    """A fetch that serves the verified local files: real bytes, no network."""
    def fetch(url, dest, max_bytes):
        if calls is not None:
            calls.append(url)
        name = "model.onnx" if url.endswith("model.onnx") else "tokenizer.json"
        shutil.copyfile(FIX_MODEL / name, dest)
        if corrupt:
            with open(dest, "r+b") as handle:
                handle.seek(100)
                handle.write(b"\xff")
    return fetch


class Snapshot:
    """Authorization oracle: returns the still-authorized records; can revoke on a given call."""

    def __init__(self, docs, revoke_on=None, revoke_id="fox", extra=()):
        self.docs, self.calls, self.revoke_on, self.revoke_id = list(docs), 0, revoke_on, revoke_id
        self.extra = list(extra)

    def __call__(self, ids):
        self.calls += 1
        live = [d for d in self.docs if not (self.revoke_on and self.calls >= self.revoke_on and d["id"] == self.revoke_id)]
        return SCOPE, [dict(d) for d in live + self.extra]


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pal-rt-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        ct._ENCODERS.pop(ct.OnnxMiniLMEncoder.name, None)

    def test_default_location_is_pinned_under_private_user_data(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            path = ct.default_model_dir()
        self.assertEqual(path, str(self.tmp / ".local/share/palimpsest/models/onnx-minilm-l6-v2" / ct.MINILM_REVISION[:12]))

    def test_install_without_confirmation_downloads_nothing(self):
        calls = []
        result = ct.install_model(str(self.tmp / "m"), confirmed=False, fetch=copy_fetch(calls=calls)) \
            if FIX_MODEL.is_dir() else ct.install_model(str(self.tmp / "m"), fetch=lambda *a: calls.append(a))
        self.assertEqual((result["ok"], result["error"]), (False, "confirmation_required"))
        self.assertEqual(calls, [])
        self.assertFalse((self.tmp / "m").exists())
        self.assertEqual(result["plan"]["download_bytes"], ct.MINILM_MODEL_BYTES + ct.MINILM_TOKENIZER_BYTES)

    def test_only_the_literal_true_confirms(self):
        for value in (1, "yes", None, [True]):
            with self.subTest(value=value):
                result = ct.install_model(str(self.tmp / "m"), confirmed=value, fetch=lambda *a: self.fail("fetched"))
                self.assertEqual(result["error"], "confirmation_required")

    def test_low_space_refuses_before_any_download_and_keeps_existing_files(self):
        target = self.tmp / "models" / "m"
        ct._private_dir(str(target))
        (target / "model.onnx").write_bytes(b"old")
        small = mock.Mock(return_value=mock.Mock(free=1024))
        result = ct.install_model(str(target), confirmed=True, fetch=lambda *a: self.fail("fetched"), disk_usage=small)
        self.assertEqual(result["error"], "insufficient_space")
        self.assertEqual((target / "model.onnx").read_bytes(), b"old")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["m"])

    def test_corrupt_download_is_rejected_cleaned_up_and_never_activated(self):
        target = self.tmp / "models" / "m"

        def bad(url, dest, max_bytes):
            Path(dest).write_bytes(b"not the pinned weights")

        result = ct.install_model(str(target), confirmed=True, fetch=bad)
        self.assertEqual(result["error"], "verification_failed")
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.iterdir()), [], "staging directory left behind")
        self.assertEqual(oct(target.parent.stat().st_mode & 0o777), "0o700")
        self.assertEqual(ct.model_state(str(target))["state"], "absent")

    def test_download_url_is_pinned_to_revision_and_host(self):
        urls = []
        ct.install_model(str(self.tmp / "m"), confirmed=True, fetch=lambda url, dest, mx: (urls.append(url), Path(dest).write_bytes(b"x")))
        self.assertTrue(urls[0].startswith(f"https://huggingface.co/{ct.MINILM_REPO}/resolve/{ct.MINILM_REVISION}/"))
        with self.assertRaises(OSError):
            ct._https_fetch("http://huggingface.co/x", str(self.tmp / "x"), 10)
        with self.assertRaises(OSError):
            ct._https_fetch("https://evil.example/x", str(self.tmp / "x"), 10)

    def test_model_states(self):
        d = self.tmp / "m"
        self.assertEqual(ct.model_state(str(d))["state"], "absent")
        d.mkdir()
        (d / "model.onnx").write_bytes(b"x")
        self.assertEqual(ct.model_state(str(d))["state"], "corrupt")
        (d / "model.onnx").unlink()
        (d / "model.onnx").symlink_to("/etc/hostname")
        self.assertEqual(ct.model_state(str(d))["files"]["model.onnx"], "unsafe")

    def test_runtime_states(self):
        with mock.patch("importlib.util.find_spec", return_value=None):
            state = ct.runtime_state()
        self.assertEqual(state["missing"], list(ct.RUNTIME_PACKAGES))
        self.assertIn(state["state"], ("missing_dependencies", "unsupported_platform"))
        with mock.patch.object(ct, "_platform_supported", return_value=False):
            self.assertEqual(ct.runtime_state()["state"], "unsupported_platform")

    def test_encoder_without_model_reports_not_installed_and_never_falls_back(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp)}):
            os.environ.pop("COG_TOKEN_MODEL_DIR", None)
            result = ct.activate_encoder()
            self.assertFalse(result["ok"])
            self.assertIn("model not installed", result["message"])
            reply = ct.dispatch(self.db, SCOPE, "index", {"records": DOCS, "encoder": ct.OnnxMiniLMEncoder.name})
        self.assertEqual((reply["ok"], reply["error"]), (False, "encoder_unavailable"))

    def test_reindex_requires_confirmation_and_changes_nothing(self):
        snap = Snapshot(DOCS)
        result = ct.stage_reindex(self.db, SCOPE, bound_ids=["fox"], snapshot=snap, model_dir=str(self.tmp / "m"))
        self.assertEqual(result["error"], "confirmation_required")
        self.assertEqual(snap.calls, 0)
        self.assertEqual(result["plan"]["rebuild_bound_sources"], 1)
        self.assertFalse((self.tmp / "m").exists())

    def test_reindex_validates_bound_ids(self):
        for ids in (None, [], ["a", "a"], [1], "fox"):
            with self.subTest(ids=ids):
                self.assertEqual(ct.stage_reindex(self.db, SCOPE, bound_ids=ids, snapshot=Snapshot(DOCS), confirmed=True)["error"], "invalid_argument")

    def test_reindex_without_runtime_does_not_download(self):
        with mock.patch.object(ct, "runtime_state", return_value={"state": "missing_dependencies", "packages": {}, "missing": ["numpy"], "provider": "CPUExecutionProvider"}):
            result = ct.stage_reindex(self.db, SCOPE, bound_ids=["fox"], snapshot=Snapshot(DOCS), confirmed=True,
                                      model_dir=str(self.tmp / "m"), fetch=lambda *a: self.fail("fetched"))
        self.assertEqual(result["error"], "runtime_unavailable")

    def test_helper_signatures_are_exposed_for_the_bridge(self):
        sigs = ct.helper_signatures()
        self.assertEqual(sorted(sigs), ["activate_encoder", "install_model", "report", "stage_reindex"])
        self.assertIn("bound_ids", sigs["stage_reindex"]["signature"])
        self.assertIn("snapshot", sigs["stage_reindex"]["signature"])
        self.assertIn("confirmed: bool = False", sigs["stage_reindex"]["signature"])
        json.dumps(sigs)

    def test_index_state_flags_foreign_and_mixed_fingerprints(self):
        enc = ct.HashContextEncoder()
        ct.register_encoder(enc.name, enc)
        self.assertEqual(ct.index_state(self.db, SCOPE)["state"], "empty")
        self.assertTrue(ct.dispatch(self.db, SCOPE, "index", {"records": DOCS})["ok"])
        self.assertEqual(ct.index_state(self.db, SCOPE)["state"], "needs_rebuild")
        self.db.execute(f"UPDATE {ct.TABLE_DOC} SET fingerprint='other' WHERE doc_id='fox'")
        self.assertEqual(ct.index_state(self.db, SCOPE)["state"], "mixed")

class Racing(Snapshot):
    """Source that changes under the reindex from call ``on``: revoke | revise | delete.

    revoke/delete remove the target from what the oracle returns; revise keeps the id
    with a new revision and different content.
    """

    def __init__(self, docs, mode, on, target="fox"):
        super().__init__(docs)
        self.mode, self.on, self.target = mode, on, target

    def current(self):
        out = []
        for d in self.docs:
            if self.calls >= self.on and d["id"] == self.target:
                if self.mode != "revise":
                    continue
                d = {**d, "revision": "r2", "content": "Completely different replacement text about gardening."}
            out.append(dict(d))
        return out

    def __call__(self, ids):
        self.calls += 1
        return SCOPE, self.current()


@unittest.skipIf(os.environ.get("COG_TOKEN_REQUIRE_REAL") is None and fixture_missing(), fixture_missing() or "")
class RealModelTests(unittest.TestCase):
    """Real onnxruntime + the pinned MiniLM weights, from the local verified fixture."""

    @classmethod
    def setUpClass(cls):
        why = fixture_missing()
        if why:
            raise AssertionError("real test BLOCKED: " + why)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pal-rt-real-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.model = self.tmp / ".local/share/palimpsest/models/onnx-minilm-l6-v2" / ct.MINILM_REVISION[:12]
        self.dbfile = self.tmp / "memory.sqlite3"
        self.db = sqlite3.connect(self.dbfile)
        self.addCleanup(self.db.close)
        for name in (ct.OnnxMiniLMEncoder.name, ct.HashContextEncoder.name):
            ct._ENCODERS.pop(name, None)
        enc = ct.HashContextEncoder()
        ct.register_encoder(enc.name, enc)
        patcher = mock.patch.dict(os.environ, {"COG_TOKEN_DEPS": str(FIX_DEPS), "HOME": str(self.tmp)})
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("COG_TOKEN_MODEL_DIR", "COG_TOKEN_ENCODER"):
            os.environ.pop(var, None)  # restored by patch.dict; no env var is needed
        ct._DEPS_ADDED = False
        self.addCleanup(ct._ENCODERS.pop, ct.OnnxMiniLMEncoder.name, None)
        # Prior working index, built before the runtime is activated.
        self.assertTrue(ct.dispatch(self.db, SCOPE, "index", {"records": DOCS, "encoder": ct.HashContextEncoder.name})["ok"])
        self.db.commit()

    def dump(self):
        return {t: self.db.execute(f"SELECT * FROM {t} ORDER BY 1,2,3,4,5").fetchall()
                for t in (ct.TABLE_DOC, ct.TABLE_VEC, ct.TABLE_TERM)}

    def reindex(self, snap, **kw):
        return ct.stage_reindex(self.db, SCOPE, bound_ids=[d["id"] for d in DOCS], snapshot=snap,
                                confirmed=True, model_dir=str(self.model), fetch=kw.pop("fetch", copy_fetch()), **kw)

    def assert_prior_kept(self, before, result, error):
        self.assertEqual((result["ok"], result["error"]), (False, error), result)
        self.assertEqual(self.dump(), before)
        self.assertEqual(ct.index_state(self.db, SCOPE)["fingerprints"][0]["fingerprint"].split("|")[0], "hash-context-v1")
        self.assertEqual(list(self.dbfile.parent.glob(".cog-token-stage-*")), [])

    def test_unavailable_then_verified_real_model_then_prior_document_query_same_process(self):
        query = {"records": DOCS, "query": "budget planning", "encoder": ct.OnnxMiniLMEncoder.name}
        # 1. unavailable: no model, no weights downloaded by anything so far.
        state = ct.report(self.db, SCOPE, str(self.model))
        self.assertEqual(state["runtime"]["state"], "ready")
        self.assertEqual(state["model"]["state"], "absent")
        self.assertEqual(state["index"]["state"], "needs_rebuild")
        self.assertFalse(state["encoder_active"])
        down = ct.dispatch(self.db, SCOPE, "search", query)
        self.assertEqual((down["ok"], down["error"]), (False, "encoder_unavailable"))
        self.assertFalse(self.model.exists())
        # 2. the human has not confirmed: still nothing downloaded or rebuilt.
        calls = []
        pending = ct.stage_reindex(self.db, SCOPE, bound_ids=["fox", "budget", "k8s"], snapshot=Snapshot(DOCS),
                                   model_dir=str(self.model), fetch=copy_fetch(calls=calls))
        self.assertEqual(pending["error"], "confirmation_required")
        self.assertEqual((calls, self.model.exists()), ([], False))
        # 3. confirm: download (local verified bytes), verify, activate, stage, swap.
        done = self.reindex(Snapshot(DOCS))
        self.assertTrue(done["ok"], done)
        self.assertEqual(done["documents"], 3)
        self.assertEqual(done["after"]["model"]["state"], "verified")
        self.assertEqual(done["after"]["index"]["state"], "current")
        self.assertTrue(done["after"]["encoder_active"])
        self.assertEqual(len(done["after"]["index"]["fingerprints"]), 1)
        self.assertTrue(done["fingerprint"].startswith("onnx-minilm-l6-v2|"))
        self.assertEqual(oct(self.model.stat().st_mode & 0o777), "0o700")
        # 4. the prior authorized document is found by the real model in this process.
        hit = ct.dispatch(self.db, SCOPE, "search", query)
        self.assertTrue(hit["ok"], hit)
        self.assertEqual(hit["results"][0]["ref"]["id"], "budget")
        self.assertEqual(ct.index_state(self.db, SCOPE)["state"], "current")
        self.assertNotIn("hash-context", json.dumps(hit))

    def test_only_bound_and_still_authorized_sources_are_rebuilt(self):
        stranger = {"id": "stranger", "revision": "r1", "content": "unbound source about gardening"}
        revoked = Snapshot(DOCS, revoke_on=1, revoke_id="fox", extra=[stranger])
        done = self.reindex(revoked)
        self.assertTrue(done["ok"], done)
        ids = {r[0] for r in self.db.execute(f"SELECT doc_id FROM {ct.TABLE_DOC}")}
        self.assertEqual(ids, {"budget", "k8s"})

    def test_corrupt_download_keeps_prior_index_and_model_location(self):
        before = self.dump()
        result = self.reindex(Snapshot(DOCS), fetch=copy_fetch(corrupt=True))
        self.assert_prior_kept(before, result, "verification_failed")
        self.assertFalse(self.model.exists())
        self.assertFalse(ct.report()["encoder_active"])

    def test_corrupt_installed_weights_are_not_activated_and_are_not_trusted(self):
        ct._private_dir(str(self.model))
        shutil.copyfile(FIX_MODEL / "tokenizer.json", self.model / "tokenizer.json")
        shutil.copyfile(FIX_MODEL / "model.onnx", self.model / "model.onnx")
        with open(self.model / "model.onnx", "r+b") as handle:
            handle.seek(4096)
            handle.write(b"\x00\x01")
        self.assertEqual(ct.model_state(str(self.model))["state"], "corrupt")
        direct = ct.activate_encoder(str(self.model))
        self.assertEqual(direct["error"], "encoder_unavailable")
        before = self.dump()
        result = self.reindex(Snapshot(DOCS), fetch=copy_fetch(corrupt=True))
        self.assert_prior_kept(before, result, "verification_failed")
        self.assertEqual(ct.model_state(str(self.model))["state"], "corrupt")  # untouched, not repaired by a bad fetch

    def test_confirmed_reinstall_repairs_corrupt_weights_atomically(self):
        ct._private_dir(str(self.model))
        (self.model / "model.onnx").write_bytes(b"truncated")
        result = ct.install_model(str(self.model), confirmed=True, fetch=copy_fetch())
        self.assertTrue(result["ok"], result)
        self.assertEqual(ct.model_state(str(self.model))["state"], "verified")
        self.assertEqual(sorted(p.name for p in self.model.parent.iterdir()), [self.model.name])
        self.assertTrue(ct.activate_encoder(str(self.model))["ok"])

    def test_low_space_keeps_prior_index(self):
        before = self.dump()
        result = self.reindex(Snapshot(DOCS), disk_usage=lambda path: mock.Mock(free=1 << 20))
        self.assert_prior_kept(before, result, "insufficient_space")
        self.assertFalse(self.model.exists(), "no download is attempted when space is short")

    def test_low_space_after_model_install_keeps_prior_index(self):
        self.assertTrue(ct.install_model(str(self.model), confirmed=True, fetch=copy_fetch())["ok"])
        before = self.dump()
        result = self.reindex(Snapshot(DOCS), disk_usage=lambda path: mock.Mock(free=1 << 20))
        self.assert_prior_kept(before, result, "insufficient_space")
        self.assertEqual(ct.model_state(str(self.model))["state"], "verified")

    def test_revocation_between_stage_and_swap_rolls_back(self):
        for when in (2, 3):  # before the write, and after it but before release
            with self.subTest(revoked_on_call=when):
                before = self.dump()
                result = self.reindex(Snapshot(DOCS, revoke_on=when))
                self.assert_prior_kept(before, result, "source_changed")
                self.assertTrue(result["rolled_back"])

    def test_revoked_source_never_enters_the_index_when_all_revoked(self):
        before = self.dump()
        result = self.reindex(Snapshot([]))
        self.assert_prior_kept(before, result, "no_authorized_sources")

    def test_encoder_failure_midway_keeps_prior_index(self):
        before = self.dump()
        real = ct.OnnxMiniLMEncoder.encode
        with mock.patch.object(ct.OnnxMiniLMEncoder, "encode", side_effect=RuntimeError("boom")):
            result = self.reindex(Snapshot(DOCS))
        self.assert_prior_kept(before, result, "stage_failed")
        self.assertIs(ct.OnnxMiniLMEncoder.encode, real)

    def test_snapshot_failure_or_foreign_scope_keeps_prior_index(self):
        before = self.dump()
        def boom(ids):
            raise PermissionError("revoked")
        self.assert_prior_kept(before, self.reindex(boom), "reindex_failed")
        self.assert_prior_kept(before, self.reindex(lambda ids: (("ns", "ws", "someone-else"), [dict(d) for d in DOCS])), "scope_mismatch")

    def test_failure_inside_the_savepoint_leaves_caller_transaction_usable(self):
        self.db.execute("CREATE TABLE marker(x)")
        self.db.execute("INSERT INTO marker VALUES (1)")  # caller's open transaction
        before = self.dump()
        result = self.reindex(Snapshot(DOCS, revoke_on=3))
        self.assert_prior_kept(before, result, "source_changed")
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.db.execute("SELECT x FROM marker").fetchall(), [(1,)])

    # -- revision / deletion / revocation races, then queries through the authorized path --

    def test_revision_deletion_and_revocation_races_roll_back_without_stale_results(self):
        for mode in ("revoke", "revise", "delete"):
            for when in (2, 3):  # before the write; after the write, before release
                with self.subTest(mode=mode, call=when):
                    before = self.dump()
                    snap = Racing(DOCS, mode, when)
                    result = self.reindex(snap)
                    self.assert_prior_kept(before, result, "source_changed")
                    self.assertTrue(result["rolled_back"])
                    self.assertEqual(snap.calls, when)
                    live = snap.current()
                    q = {"records": live, "query": "quick brown fox", "encoder": ct.HashContextEncoder.name}
                    got = ct.dispatch(self.db, SCOPE, "search", q)
                    self.assertTrue(got["ok"], got)
                    self.assertNotIn("fox", {r["ref"]["id"] for r in got["results"]}, got)
                    if mode == "revise":
                        self.assertEqual(got["excluded"]["stale_count"], 1)
                    bounded = ct.dispatch(self.db, SCOPE, "search_bounded", q)
                    self.assertTrue(bounded["ok"], bounded)
                    self.assertNotIn("fox", {r["ref"]["id"] for r in bounded["results"]}, bounded)
                    # MiniLM is active in the process but the index was never swapped
                    mini = ct.dispatch(self.db, SCOPE, "search",
                                       {"records": live, "query": "budget planning", "encoder": ct.OnnxMiniLMEncoder.name})
                    self.assertEqual(mini["results"], [])
                    self.assertEqual(
                        mini["excluded"]["model_mismatch_count"] + mini["excluded"]["stale_count"], len(live))
                    self.assertEqual(mini["scanned"], 0)
                    self.assertEqual(ct.index_state(self.db, SCOPE)["state"], "needs_rebuild")

    def test_race_after_swap_never_returns_stale_revision_or_deleted_document(self):
        done = self.reindex(Snapshot(DOCS))
        self.assertTrue(done["ok"], done)
        mini = ct.OnnxMiniLMEncoder.name
        for mode in ("revise", "delete", "revoke"):
            with self.subTest(mode=mode):
                live = Racing(DOCS, mode, 0).current()
                q = {"records": live, "query": "quick brown fox", "encoder": mini}
                for op in ("search", "search_bounded"):
                    got = ct.dispatch(self.db, SCOPE, op, q)
                    self.assertTrue(got["ok"], got)
                    self.assertNotIn("fox", {r["ref"]["id"] for r in got["results"]}, (op, got))
                ok = ct.dispatch(self.db, SCOPE, "search", {**q, "records": DOCS})
                self.assertEqual(ok["results"][0]["ref"], {"id": "fox", "revision": "r1"})

    def test_managed_defaults_race_with_pinned_weights_and_no_overrides(self):
        """No model dir argument, no COG_TOKEN_* variable: weights at the pinned default location."""
        for var in ("COG_TOKEN_DEPS", "COG_TOKEN_ENCODER", "COG_TOKEN_MODEL_DIR"):
            self.assertNotIn(var, os.environ) if var != "COG_TOKEN_DEPS" else None
        default = Path(ct.default_model_dir())
        self.assertTrue(str(default).startswith(str(self.tmp)))
        ct._private_dir(str(default))
        for name in ("model.onnx", "tokenizer.json"):
            shutil.copyfile(FIX_MODEL / name, default / name)

        def no_net(url, dest, max_bytes):
            raise AssertionError("verified local weights must not be downloaded")

        ids = [d["id"] for d in DOCS]
        for mode in ("revise", "delete", "revoke"):
            before = self.dump()
            result = ct.stage_reindex(self.db, SCOPE, bound_ids=ids, snapshot=Racing(DOCS, mode, 3),
                                      confirmed=True, fetch=no_net)
            self.assert_prior_kept(before, result, "source_changed")
        done = ct.stage_reindex(self.db, SCOPE, bound_ids=ids, snapshot=Snapshot(DOCS), confirmed=True, fetch=no_net)
        self.assertTrue(done["ok"], done)
        hit = ct.dispatch(self.db, SCOPE, "search",
                          {"records": DOCS, "query": "budget planning", "encoder": ct.OnnxMiniLMEncoder.name})
        self.assertEqual(hit["results"][0]["ref"]["id"], "budget")

    def test_fresh_managed_environment_process_has_no_cog_token_variables(self):
        """A separate interpreter in a venv where the semantic extra is simply installed.

        The venv's site-packages gets a .pth to the verified fixture runtime (standing in
        for ``pip install .[semantic]``); the process environment has no COG_TOKEN_*
        variable at all, HOME is a temp dir, the weights are the verified local copy at the
        pinned default location, and the network fetcher is replaced by one that fails.
        """
        import subprocess
        import venv

        venv_dir = self.tmp / "venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(venv_dir)
        site = next((venv_dir / "lib").glob("python*/site-packages"))
        # Domain modules can move; expose the import root of the package itself.
        import palimpsest
        package_root = Path(palimpsest.__file__).resolve().parent.parent
        (site / "managed-extra.pth").write_text(f"{FIX_DEPS}\n{package_root}\n")
        default = self.tmp / ".local/share/palimpsest/models/onnx-minilm-l6-v2" / ct.MINILM_REVISION[:12]
        ct._private_dir(str(default))
        for name in ("model.onnx", "tokenizer.json"):
            shutil.copyfile(FIX_MODEL / name, default / name)
        script = self.tmp / "managed_probe.py"
        script.write_text(PROBE)
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.tmp)}
        out = subprocess.run([str(venv_dir / "bin/python"), str(script), str(self.dbfile)],
                             env=env, capture_output=True, text=True, timeout=240, cwd=str(self.tmp))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        got = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(got["environ"], [])
        self.assertEqual(got["runtime"], "ready")
        self.assertEqual((got["model_before"], got["index_before"]), ("verified", "needs_rebuild"))
        self.assertEqual(got["fetch_calls"], 0)
        self.assertEqual(got["races"], ["source_changed"] * 3)
        self.assertTrue(got["swapped"])
        self.assertEqual(got["index_after"], "current")
        self.assertTrue(got["fp"].startswith("onnx-minilm-l6-v2|"))
        self.assertEqual(got["top"], "budget")
        self.assertEqual(got["stale_top"], [])


PROBE = '''
import json, os, sqlite3, sys
from palimpsest import cog_token as ct
S = ("ns", "ws", "owner")
D = [{"id": "fox", "revision": "r1", "content": "The quick brown fox jumps over the lazy dog."},
     {"id": "budget", "revision": "r1", "content": "Quarterly revenue forecast and budget planning meeting notes."},
     {"id": "k8s", "revision": "r1", "content": "Kubernetes cluster upgrade and node drain procedure."}]
calls = []
def fetch(url, dest, n):
    calls.append(url); raise RuntimeError("no network")
def race(mode, on):
    n = [0]
    def snap(ids):
        n[0] += 1
        out = []
        for d in D:
            if n[0] >= on and d["id"] == "fox":
                if mode != "revise":
                    continue
                d = dict(d, revision="r2", content="different gardening text")
            out.append(dict(d))
        return S, out
    return snap
db = sqlite3.connect(sys.argv[1])
rep = ct.report(db, S)
ids = [d["id"] for d in D]
races = [ct.stage_reindex(db, S, bound_ids=ids, snapshot=race(m, 3), confirmed=True, fetch=fetch).get("error")
         for m in ("revoke", "revise", "delete")]
done = ct.stage_reindex(db, S, bound_ids=ids, snapshot=lambda i: (S, [dict(d) for d in D]), confirmed=True, fetch=fetch)
enc = ct.OnnxMiniLMEncoder.name
hit = ct.dispatch(db, S, "search", {"records": D, "query": "budget planning", "encoder": enc})
live = [d for d in D if d["id"] != "fox"]
stale = ct.dispatch(db, S, "search_bounded", {"records": live, "query": "quick brown fox", "encoder": enc})
print(json.dumps({"environ": sorted(k for k in os.environ if k.startswith("COG_TOKEN")),
    "runtime": rep["runtime"]["state"], "model_before": rep["model"]["state"], "index_before": rep["index"]["state"],
    "fetch_calls": len(calls), "races": races, "swapped": done.get("swapped"),
    "index_after": done["after"]["index"]["state"], "fp": done["fingerprint"],
    "top": hit["results"][0]["ref"]["id"],
    "stale_top": [r["ref"]["id"] for r in stale["results"] if r["ref"]["id"] == "fox"]}))
'''


if __name__ == "__main__":
    unittest.main()
