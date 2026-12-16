"""Executable proof of the default managed full install, then MiniLM from that install.

Runs the committed tree's real ``install.sh`` (default profile; ``--help`` is only forwarded
to the final ``palimpsest setup`` so the non-interactive run ends cleanly) into a brand-new
dedicated venv under a temp HOME. Nothing is injected: no ``.pth``, no ``sys.path`` edit, no
PYTHONPATH, no COG_TOKEN_* variable. pip runs offline against a wheelhouse (an explicit
fixture step, see scripts/fetch_full_install_wheelhouse.sh); that is test plumbing, not an
install extra.

Environment:
    PALIMPSEST_FULL_INSTALL_WHEELHOUSE  wheel directory (default
        ~/.local/share/palimpsest-cogtoken/wheelhouse-cp<major><minor>)
    COG_TOKEN_FIXTURE_MODEL             verified MiniLM weights (default as test_cog_token_runtime)
    PALIMPSEST_REQUIRE_FULL_INSTALL=1   a missing wheelhouse/weights/git is a failure, not a skip
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home() / ".local/share/palimpsest-cogtoken"
TAG = f"cp{sys.version_info.major}{sys.version_info.minor}"
WHEELHOUSE = Path(os.environ.get("PALIMPSEST_FULL_INSTALL_WHEELHOUSE", HOME / f"wheelhouse-{TAG}"))
MODEL = Path(os.environ.get("COG_TOKEN_FIXTURE_MODEL", HOME / "model"))
FILES = ("model.onnx", "tokenizer.json")


def blocker() -> str | None:
    if not sys.platform.startswith("linux"):
        return "linux only"
    if shutil.which("git") is None or shutil.which("bash") is None:
        return "git and bash required"
    if not WHEELHOUSE.is_dir() or not any(WHEELHOUSE.glob("*.whl")):
        return f"wheelhouse missing: run scripts/fetch_full_install_wheelhouse.sh {WHEELHOUSE}"
    if not all((MODEL / name).is_file() for name in FILES):
        return f"verified MiniLM weights missing under {MODEL}"
    return None


PROBE = '''
import json, os, sqlite3, sys, sysconfig
from pathlib import Path
venv = Path(sys.prefix).resolve()
base = Path(sys.base_prefix).resolve()
import numpy, onnxruntime, tokenizers
import palimpsest
from palimpsest import cog_token as ct
mods = {m.__name__: str(Path(m.__file__).resolve()) for m in (palimpsest, numpy, onnxruntime, tokenizers)}
site = Path(sysconfig.get_paths()["purelib"]).resolve()
pth = {p.name: [l for l in p.read_text().splitlines() if l and not l.startswith("import")]
       for p in site.glob("*.pth")}
def inside(p, root):
    p = Path(p).resolve()
    return p == root or root in p.parents
outside = [p for p in sys.path if p and not inside(p, venv) and not inside(p, base)]
S = ("ns", "ws", "owner")
D = [{"id": "fox", "revision": "r1", "content": "The quick brown fox jumps over the lazy dog."},
     {"id": "budget", "revision": "r1", "content": "Quarterly revenue forecast and budget planning meeting notes."},
     {"id": "k8s", "revision": "r1", "content": "Kubernetes cluster upgrade and node drain procedure."}]
calls = []
def fetch(url, dest, n):
    calls.append(url); raise RuntimeError("no network")
db = sqlite3.connect(sys.argv[1])
rep = ct.report(db, S)
done = ct.stage_reindex(db, S, bound_ids=[d["id"] for d in D], snapshot=lambda i: (S, [dict(d) for d in D]),
                        confirmed=True, fetch=fetch)
hit = ct.dispatch(db, S, "search", {"records": D, "query": "budget planning", "encoder": ct.OnnxMiniLMEncoder.name})
print(json.dumps({"venv": str(venv), "mods": mods, "pth": pth, "outside": outside,
    "environ": sorted(k for k in os.environ if k.startswith(("COG_TOKEN", "PYTHON"))), "isolated": sys.flags.isolated,
    "runtime": rep["runtime"]["state"], "model_before": rep["model"]["state"], "fetch_calls": len(calls),
    "swapped": done.get("swapped"), "index_after": done["after"]["index"]["state"], "fp": done["fingerprint"],
    "top": hit["results"][0]["ref"]["id"]}))
'''


@unittest.skipIf(os.environ.get("PALIMPSEST_REQUIRE_FULL_INSTALL") is None and blocker(), blocker() or "")
class FullManagedInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if blocker():
            raise AssertionError(blocker())
        cls._tmp = tempfile.TemporaryDirectory(prefix="pal-full-install-")
        cls.tmp = Path(cls._tmp.name).resolve()
        cls.home = cls.tmp / "home"
        cls.outside = cls.tmp / "outside"
        cls.tree = cls.tmp / "tree"
        cls.venv = cls.home / ".local/share/palimpsest/cli"
        for path in (cls.home, cls.outside, cls.tree):
            path.mkdir()
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", "HEAD"], capture_output=True, check=True)
        subprocess.run(["tar", "-x", "-C", str(cls.tree)], input=archive.stdout, check=True)
        cls.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(cls.home), "PYTHON": sys.executable,
                   "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(WHEELHOUSE), "PIP_NO_INPUT": "1",
                   "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
        cls.install = subprocess.run(["bash", str(cls.tree / "install.sh"), "--help"], env=cls.env,
                                     capture_output=True, text=True, timeout=900, cwd=str(cls.outside),
                                     stdin=subprocess.DEVNULL)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def py(self, *args):
        env = {k: v for k, v in self.env.items() if k != "PYTHON"}  # PYTHON only picks the installer's interpreter
        return subprocess.run([str(self.venv / "bin/python"), *args], env=env, capture_output=True,
                              text=True, cwd=str(self.outside), timeout=600, stdin=subprocess.DEVNULL)

    def test_default_installer_made_a_full_dedicated_venv(self):
        self.assertEqual(self.install.returncode, 0, self.install.stdout + self.install.stderr)
        self.assertIn("Install profile: full", self.install.stderr)
        self.assertEqual((self.venv / "palimpsest-install-profile").read_text().strip(), "full")

    def test_pip_check_is_clean(self):
        self.assertEqual(self.install.returncode, 0, self.install.stderr)
        out = self.py("-m", "pip", "check")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_minilm_prior_doc_query_from_the_installed_environment_with_local_weights(self):
        self.assertEqual(self.install.returncode, 0, self.install.stderr)
        revision = self.py("-I", "-c", "from palimpsest import cog_token as ct; print(ct.MINILM_REVISION[:12])")
        self.assertEqual(revision.returncode, 0, revision.stderr)
        target = self.home / ".local/share/palimpsest/models/onnx-minilm-l6-v2" / revision.stdout.strip()
        target.mkdir(parents=True, mode=0o700)
        for name in FILES:
            shutil.copyfile(MODEL / name, target / name)
        (self.outside / "probe.py").write_text(PROBE)
        out = self.py("-I", str(self.outside / "probe.py"), str(self.outside / "state.db"))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        got = json.loads(out.stdout.strip().splitlines()[-1])
        venv = Path(got["venv"])
        self.assertEqual(venv, self.venv.resolve())
        for name, path in got["mods"].items():
            self.assertTrue(Path(path).is_relative_to(venv), f"{name} resolved outside the venv: {path}")
            self.assertFalse(Path(path).is_relative_to(ROOT))
        self.assertEqual(got["outside"], [])
        for name, lines in got["pth"].items():
            for line in lines:
                self.assertTrue(Path(line).resolve().is_relative_to(venv), f"{name} injects {line}")
        self.assertEqual(got["environ"], [])
        self.assertEqual(got["isolated"], 1)
        self.assertEqual((got["runtime"], got["model_before"]), ("ready", "verified"))
        self.assertEqual(got["fetch_calls"], 0)
        self.assertTrue(got["swapped"])
        self.assertEqual(got["index_after"], "current")
        self.assertTrue(got["fp"].startswith("onnx-minilm-l6-v2|"))
        self.assertEqual(got["top"], "budget")


if __name__ == "__main__":
    unittest.main()
