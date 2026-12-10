"""Release-driven Hermes and Claude Code client updates.

Hermetic tests always run. Tests that drive the real ``claude`` and ``hermes``
executables run only when ``PALIMPSEST_CLIENT_UPDATE_HOSTS=1`` and the
executable exists; each uses a disposable config directory and a local fixture
repository, never the operator's profile.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import build_claude_code_plugin as claude_plugin  # noqa: E402
from scripts import publish_client_updates as publish  # noqa: E402
from tests import client_update_fixture as fx  # noqa: E402

HOSTS = os.environ.get("PALIMPSEST_CLIENT_UPDATE_HOSTS") == "1"


class Scratch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="palimpsest-client-updates-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


class ClaudePluginBuildTests(unittest.TestCase):
    def test_committed_plugin_matches_builder(self):
        self.assertEqual(claude_plugin.check(), [])

    def test_manifest_is_content_only_and_declares_no_backend(self):
        manifest = json.loads((claude_plugin.PLUGIN / ".claude-plugin/plugin.json").read_text())
        for forbidden in (
            "mcpServers", "userConfig", "hooks", "commands", "agents", "bin",
            "lspServers", "monitors", "channels", "env", "dependencies",
        ):
            self.assertNotIn(forbidden, manifest)
        files = {p.relative_to(claude_plugin.PLUGIN).as_posix()
                 for p in claude_plugin.PLUGIN.rglob("*") if p.is_file()}
        self.assertEqual(files, set(claude_plugin.GENERATED))
        self.assertFalse(any(name.endswith((".mcp.json", ".sh", ".py")) for name in files))

    def test_plugins_carry_no_updater_or_credentials(self):
        # Hermes catalog rule 3 forbids self-updating code; Claude pins by commit.
        blob = b"".join(
            path.read_bytes()
            for base in (claude_plugin.PLUGIN, ROOT / publish.HERMES_SUBDIR)
            for path in base.rglob("*")
            if path.is_file() and path.suffix != ".pyc"
        ).lower()
        for needle in (b"releases/latest", b"api.github.com", b"self_update", b"pip install"):
            self.assertNotIn(needle, blob, needle)

    def test_builder_refuses_unexpected_files_and_reports_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "plugin"
            claude_plugin.build(output)
            claude_plugin.build(output)  # idempotent
            (output / "extra.txt").write_text("x")
            with self.assertRaises(ValueError):
                claude_plugin.build(output)
            self.assertTrue((output / "extra.txt").exists())
            self.assertIn("unexpected file extra.txt", claude_plugin.check(output))
            (output / "extra.txt").unlink()
            (output / "README.md").write_text("tampered")
            self.assertIn("drift README.md", claude_plugin.check(output))


class ProposalTests(Scratch):
    @staticmethod
    def published_in(remote):
        return lambda repo, tag, sha: publish.verify_published(repo, tag, sha, str(remote))

    def propose(self, repo, tag, name="out", **kwargs):
        kwargs.setdefault("require_reachable_from", "main")
        kwargs.setdefault("publication_check", self.published_in(repo))
        return publish.propose(repo, tag, self.tmp / name, **kwargs)

    def test_proposal_pins_the_tagged_commit_and_claims_no_delivery(self):
        repo = fx.init_repo(self.tmp)
        sha = fx.git(repo, "rev-parse", "v0.17.0^{commit}")
        manifest = self.propose(repo, "v0.17.0")
        self.assertEqual(manifest["sha"], sha)
        self.assertIs(manifest["users_received"], False)
        self.assertEqual(manifest["hermes"]["state"], "proposal_not_submitted")
        self.assertEqual(manifest["claude_code"]["state"], "proposal_not_merged")
        entry = (self.tmp / "out/hermes-catalog/palimpsest.yaml").read_text()
        self.assertIn(f'sha: "{sha}"', entry)
        self.assertIn('subdir: "integrations/hermes/plugin"', entry)
        self.assertIn('version: "0.17.0"', entry)
        market = json.loads((self.tmp / "out/claude-code/marketplace.json").read_text())
        source = market["plugins"][0]["source"]
        self.assertEqual((source["source"], source["sha"], source["ref"]),
                         ("git-subdir", sha, "v0.17.0"))
        proposal = (self.tmp / "out/PROPOSAL.md").read_text()
        self.assertIn("pending catalog review", proposal)
        self.assertIn("No user receives an update", proposal)

    def test_annotated_tag_resolves_to_the_commit(self):
        repo = fx.init_repo(self.tmp)
        sha = fx.release(repo, "0.17.1", annotated=True)
        self.assertEqual(self.propose(repo, "v0.17.1")["sha"], sha)

    def test_output_is_deterministic(self):
        repo = fx.init_repo(self.tmp)
        self.propose(repo, "v0.17.0", "a")
        self.propose(repo, "v0.17.0", "b")
        for relative in ("hermes-catalog/palimpsest.yaml", "claude-code/marketplace.json",
                         "client-updates.json"):
            self.assertEqual((self.tmp / "a" / relative).read_bytes(),
                             (self.tmp / "b" / relative).read_bytes())

    def test_refusals_write_nothing(self):
        repo = fx.init_repo(self.tmp)
        fx.git(repo, "tag", "v0.18.0-rc.1")
        fx.git(repo, "tag", "v0.18.0")  # tag version != pyproject version
        for tag, message in (("v0.18.0-rc.1", "stable"), ("v9.9.9", "resolve"),
                             ("v0.18.0", "declares")):
            with self.subTest(tag=tag), self.assertRaisesRegex(publish.ReleaseError, message):
                self.propose(repo, tag, "refused")
            self.assertFalse((self.tmp / "refused").exists())

    def test_unmerged_tag_is_refused(self):
        repo = fx.init_repo(self.tmp)
        fx.git(repo, "checkout", "-q", "-b", "side")
        fx.release(repo, "0.17.1")
        fx.git(repo, "checkout", "-q", "main")
        with self.assertRaisesRegex(publish.ReleaseError, "not reachable"):
            self.propose(repo, "v0.17.1")

    def test_drifted_plugin_in_the_tag_is_refused(self):
        repo = fx.init_repo(self.tmp)
        (repo / publish.HERMES_SUBDIR / "retrieval.py").write_text("# edited by hand\n")
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "hand edit")
        fx.git(repo, "tag", "-f", "v0.17.0")
        with self.assertRaisesRegex(publish.ReleaseError, "Hermes plugin retrieval.py"):
            self.propose(repo, "v0.17.0")

    def test_claude_plugin_that_declares_a_server_is_refused(self):
        repo = fx.init_repo(self.tmp)
        manifest = repo / claude_plugin.PLUGIN_RELATIVE / ".claude-plugin/plugin.json"
        data = json.loads(manifest.read_text())
        data["mcpServers"] = {"palimpsest": {"command": "palimpsest-mcp"}}
        manifest.write_text(json.dumps(data, indent=2) + "\n")
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "second writer")
        fx.git(repo, "tag", "-f", "v0.17.0")
        with self.assertRaisesRegex(publish.ReleaseError, "Claude Code plugin"):
            self.propose(repo, "v0.17.0")

    def test_existing_output_directory_is_not_clobbered(self):
        repo = fx.init_repo(self.tmp)
        target = self.tmp / "keep"
        target.mkdir()
        (target / "mine.txt").write_text("keep me")
        with self.assertRaisesRegex(publish.ReleaseError, "not a previous proposal"):
            self.propose(repo, "v0.17.0", "keep")
        self.assertEqual((target / "mine.txt").read_text(), "keep me")

    def test_unpublished_local_tag_is_refused_by_default(self):
        repo = fx.init_repo(self.tmp)
        empty = self.tmp / "canonical.git"
        fx.git(self.tmp, "init", "--bare", "-q", str(empty))
        with self.assertRaisesRegex(publish.ReleaseError, "not published"):
            self.propose(repo, "v0.17.0", "unpub", publication_check=self.published_in(empty))
        self.assertFalse((self.tmp / "unpub").exists())

    def test_tag_published_at_a_different_commit_is_refused(self):
        repo = fx.init_repo(self.tmp)
        other = self.tmp / "other"
        other.mkdir()
        other_repo = fx.init_repo(other)
        fx.git(other_repo, "commit", "--allow-empty", "-q", "-m", "diverge")
        fx.git(other_repo, "tag", "-f", "v0.17.0")
        with self.assertRaisesRegex(publish.ReleaseError, "refusing"):
            self.propose(repo, "v0.17.0", "moved2", publication_check=self.published_in(other_repo))
        self.assertFalse((self.tmp / "moved2").exists())

    def test_unreachable_remote_refuses_instead_of_assuming(self):
        repo = fx.init_repo(self.tmp)
        with self.assertRaisesRegex(publish.ReleaseError, "cannot verify"):
            self.propose(repo, "v0.17.0", "nr", publication_check=self.published_in(self.tmp / "missing.git"))

    def test_local_candidate_is_explicit_unpublished_and_has_no_marketplace(self):
        repo = fx.init_repo(self.tmp)
        manifest = self.propose(repo, "v0.17.0", "cand", local_candidate=True)
        self.assertIs(manifest["published"], False)
        self.assertIs(manifest["users_received"], False)
        with self.assertRaisesRegex(publish.ReleaseError, "publication path"):
            self.propose(repo, "v0.17.0", "cand2", local_candidate=True,
                         marketplace_file=repo / ".claude-plugin/marketplace.json")


    def test_production_gate_requires_a_stable_published_github_release(self):
        repo = fx.init_repo(self.tmp)
        original = publish.verify_published
        publish.verify_published = lambda *a: None  # tag-to-commit is covered above; isolate the release lookup
        self.addCleanup(setattr, publish, "verify_published", original)
        sha = publish._git(repo, "rev-parse", "v0.17.0^{commit}")
        ok = {"tag_name": "v0.17.0", "draft": False, "prerelease": False}
        publish.verify_release(repo, "v0.17.0", sha, fetch_json=lambda url: ok)
        self.assertTrue(publish.RELEASE_API.startswith("https://api.github.com/repos/starhound/palimpsest-memory/"))
        for bad, message in (
            (None, "cannot verify a published GitHub release"),
            ({"tag_name": "v9.9.9", "draft": False, "prerelease": False}, "reports tag"),
            ({"tag_name": "v0.17.0", "draft": True, "prerelease": False}, "draft or prerelease"),
            ({"tag_name": "v0.17.0", "draft": False, "prerelease": True}, "draft or prerelease"),
        ):
            with self.assertRaisesRegex(publish.ReleaseError, message):
                publish.verify_release(repo, "v0.17.0", sha, fetch_json=lambda url, bad=bad: bad)

    def test_cli_cannot_point_production_at_another_remote(self):
        with self.assertRaises(SystemExit) as raised:
            publish.main(["propose", "--tag", "v0.17.0", "--output", str(self.tmp / "o"), "--remote", str(self.tmp)])
        self.assertEqual(raised.exception.code, 2)

    def test_stray_manifest_name_does_not_make_a_directory_deletable(self):
        repo = fx.init_repo(self.tmp)
        for body in ("not json", json.dumps({"schema": "something-else"})):
            target = self.tmp / "stray"
            if target.exists():
                shutil.rmtree(target)
            target.mkdir()
            (target / "client-updates.json").write_text(body)
            (target / "precious.txt").write_text("keep me")
            with self.assertRaisesRegex(publish.ReleaseError, "not a previous proposal"):
                self.propose(repo, "v0.17.0", "stray")
            self.assertEqual((target / "precious.txt").read_text(), "keep me")

    def test_regeneration_replaces_only_owned_files_and_refuses_foreign_ones(self):
        repo = fx.init_repo(self.tmp)
        self.propose(repo, "v0.17.0", "regen")
        out = self.tmp / "regen"
        self.propose(repo, "v0.17.0", "regen")  # a real previous proposal is replaced
        self.assertTrue((out / "client-updates.json").is_file())
        (out / "extra.txt").write_text("mine")
        with self.assertRaisesRegex(publish.ReleaseError, "unrecognised: extra.txt"):
            self.propose(repo, "v0.17.0", "regen")
        self.assertEqual((out / "extra.txt").read_text(), "mine")
        (out / "extra.txt").unlink()
        (out / "claude-code" / "notes.md").write_text("mine too")
        with self.assertRaisesRegex(publish.ReleaseError, "notes.md"):
            self.propose(repo, "v0.17.0", "regen")
        self.assertEqual((out / "claude-code" / "notes.md").read_text(), "mine too")

    def test_symlinked_output_is_refused(self):
        repo = fx.init_repo(self.tmp)
        real = self.tmp / "real"
        real.mkdir()
        (self.tmp / "link").symlink_to(real)
        with self.assertRaisesRegex(publish.ReleaseError, "plain directory"):
            self.propose(repo, "v0.17.0", "link")

    def test_marketplace_file_ownership_monotonicity_and_immutability(self):
        repo = fx.init_repo(self.tmp)
        market = self.tmp / "marketplace.json"
        self.propose(repo, "v0.17.0", "one", marketplace_file=market)
        first = market.read_bytes()
        self.propose(repo, "v0.17.0", "again", marketplace_file=market)  # idempotent
        self.assertEqual(market.read_bytes(), first)
        sha2 = fx.release(repo, "0.17.1")
        self.propose(repo, "v0.17.1", "two", marketplace_file=market)
        self.assertEqual(json.loads(market.read_text())["plugins"][0]["source"]["sha"], sha2)
        # A release never moves: re-tagging 0.17.1 to another commit is refused.
        retrieval = repo / "palimpsest/retrieval.py"
        retrieval.write_text(retrieval.read_text() + "# moved\n")
        fx.rebuild_plugins(repo)
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "rewrite 0.17.1")
        fx.git(repo, "tag", "-f", "v0.17.1")
        before = market.read_bytes()
        with self.assertRaisesRegex(publish.ReleaseError, "never moves"):
            self.propose(repo, "v0.17.1", "moved", marketplace_file=market)
        self.assertEqual(market.read_bytes(), before)
        self.assertFalse((self.tmp / "moved").exists() and any((self.tmp / "moved").iterdir()))
        # Downgrade is refused.
        with self.assertRaisesRegex(publish.ReleaseError, "downgrade"):
            self.propose(repo, "v0.17.0", "down", marketplace_file=market)
        self.assertEqual(market.read_bytes(), before)

    def test_foreign_marketplace_file_is_never_overwritten(self):
        repo = fx.init_repo(self.tmp)
        for text in ('{"name": "mine", "plugins": []}', "{not json", json.dumps({
                "name": "palimpsest", "owner": {"name": "x"},
                "plugins": [{"name": "palimpsest", "source": "./p", "version": "0.1.0"}]})):
            market = self.tmp / "foreign.json"
            market.write_text(text)
            with self.subTest(text=text[:20]), self.assertRaises(publish.ReleaseError):
                self.propose(repo, "v0.17.0", "f", marketplace_file=market)
            self.assertEqual(market.read_text(), text)


class StatusTests(Scratch):
    def test_status_separates_listing_from_user_receipt(self):
        repo = fx.init_repo(self.tmp)
        manifest = publish.propose(repo, "v0.17.0", self.tmp / "o", require_reachable_from="main",
                                   publication_check=ProposalTests.published_in(repo))
        sha = manifest["sha"]

        def reader(catalog, market):
            return lambda url: catalog if "catalog" in url else market

        def report(catalog, market):
            return publish.status(manifest, fetch_json=reader(catalog, market))

        self.assertEqual(report({"entries": []}, {"plugins": []})["hermes_catalog"], "not_listed")
        self.assertEqual(report(None, None)["claude_marketplace"], "unreachable")
        other = {"entries": [{"name": "palimpsest", "sha": "0" * 40}]}
        self.assertEqual(report(other, {})["hermes_catalog"], "listed_other_commit")
        listed = {"entries": [{"name": "palimpsest", "sha": sha}]}
        market = {"plugins": [{"name": "palimpsest", "source": {"sha": sha}}]}
        result = report(listed, market)
        self.assertEqual((result["hermes_catalog"], result["claude_marketplace"]),
                         ("listed_at_release", "listed_at_release"))
        self.assertTrue(result["users_received"].startswith("unknown"))


@unittest.skipUnless(HOSTS and shutil.which("claude"),
                     "set PALIMPSEST_CLIENT_UPDATE_HOSTS=1 with the claude CLI available")
class ClaudeCodeHostTests(Scratch):
    def run_claude(self, *arguments, path=None):
        environment = {
            "PATH": path or os.environ["PATH"],
            "HOME": str(self.tmp),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "XDG_STATE_HOME": str(self.tmp / "state"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        return subprocess.run([shutil.which("claude"), *arguments], env=environment,
                              capture_output=True, text=True, cwd=self.tmp, timeout=180)

    def installed(self):
        record = json.loads((self.config / "plugins/installed_plugins.json").read_text())
        (item,) = record["plugins"]["palimpsest@palimpsest"]
        return item

    def setup_state(self):
        data = json.loads((self.config / ".claude.json").read_text())
        receipt = (self.config / ".claude.json.palimpsest-install.json").read_bytes()
        return data["mcpServers"]["palimpsest"], receipt

    def test_two_releases_update_plugin_and_leave_setup_owned_backend_alone(self):
        from integrations.claude_code import config

        self.config = self.tmp / "claude-config"
        self.config.mkdir()
        repo = fx.init_repo(self.tmp)
        url = "file://" + str(repo)
        market = repo / ".claude-plugin/marketplace.json"
        publish.propose(repo, "v0.17.0", self.tmp / "p1", marketplace_file=market,
                        require_reachable_from="main", clone_url=url,
                        publication_check=ProposalTests.published_in(repo))
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "marketplace 0.17.0")
        config.install(self.config / ".claude.json", db=self.tmp / "memory.sqlite3",
                       state=self.tmp / "state" / "palimpsest" / "mcp-stdio")
        owned_before = self.setup_state()
        self.assertTrue(Path(owned_before[0]["command"]).is_absolute())

        for command in (("plugin", "marketplace", "add", str(repo)),
                        ("plugin", "install", "palimpsest@palimpsest")):
            result = self.run_claude(*command)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        first = self.installed()
        self.assertEqual(first["version"], "0.17.0")
        first_path = Path(first["installPath"])
        self.assertTrue((first_path / "skills/palimpsest-memory/SKILL.md").is_file())
        self.assertFalse((first_path / ".mcp.json").exists())
        frozen = {p.relative_to(first_path).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in first_path.rglob("*") if p.is_file()}

        # Native spawn proof with no interactive-shell PATH: the setup-owned absolute
        # launcher connects and is the only palimpsest server Claude Code starts.
        listing = self.run_claude("mcp", "list", path="/usr/bin:/bin")
        self.assertIn("✔ Connected", listing.stdout, listing.stdout + listing.stderr)
        self.assertEqual(listing.stdout.count("palimpsest:"), 1, listing.stdout)
        self.assertIn(str(self.tmp / "memory.sqlite3"), listing.stdout)

        sha2 = fx.release(repo, "0.17.1")
        publish.propose(repo, "v0.17.1", self.tmp / "p2", marketplace_file=market,
                        require_reachable_from="main", clone_url=url,
                        publication_check=ProposalTests.published_in(repo))
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "marketplace 0.17.1")
        for command in (("plugin", "marketplace", "update", "palimpsest"),
                        ("plugin", "update", "palimpsest@palimpsest")):
            result = self.run_claude(*command)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        second = self.installed()
        self.assertEqual((second["version"], second["gitCommitSha"]), ("0.17.1", sha2))
        # Immutable: the prior version's payload is byte-identical; the host only adds
        # its own `.orphaned_at` garbage-collection marker beside it.
        self.assertEqual(frozen, {p.relative_to(first_path).as_posix():
                                  hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in first_path.rglob("*")
                                  if p.is_file() and p.name != ".orphaned_at"})
        # Same backend: setup-owned entry and receipt unchanged, still connects.
        self.assertEqual(self.setup_state(), owned_before)
        listing = self.run_claude("mcp", "list", path="/usr/bin:/bin")
        self.assertIn("✔ Connected", listing.stdout)
        self.assertIn(str(self.tmp / "memory.sqlite3"), listing.stdout)

        # Failure: a marketplace pin at a commit that does not exist installs nothing.
        bad = json.loads(market.read_text())
        bad["plugins"][0]["version"] = "0.17.2"
        bad["plugins"][0]["source"]["sha"] = "f" * 40
        market.write_text(json.dumps(bad, indent=2) + "\n")
        fx.git(repo, "add", "-A")
        fx.git(repo, "commit", "-q", "-m", "bad pin")
        self.run_claude("plugin", "marketplace", "update", "palimpsest")
        self.run_claude("plugin", "update", "palimpsest@palimpsest")
        self.assertEqual(self.installed()["version"], "0.17.1")
        self.assertEqual(self.setup_state(), owned_before)


@unittest.skipUnless(HOSTS and shutil.which("hermes"),
                     "set PALIMPSEST_CLIENT_UPDATE_HOSTS=1 with the hermes CLI available")
class HermesHostTests(Scratch):
    def run_hermes(self, *arguments):
        environment = dict(os.environ, HERMES_HOME=str(self.home),
                           HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9")
        return subprocess.run(["hermes", *arguments], env=environment, capture_output=True,
                              text=True, cwd=self.tmp, timeout=240)

    def test_catalog_entry_is_read_by_hermes_and_pinned_installs_keep_the_profile(self):
        self.home = self.tmp / "hermes-home"
        (self.home / "cache").mkdir(parents=True)
        repo = fx.init_repo(self.tmp)
        sha1 = fx.git(repo, "rev-parse", "HEAD")
        sha2 = fx.release(repo, "0.17.1")

        # Hermes' own loader parses the proposed entry from a seeded live-catalog cache.
        # Offline: the proxy is dead, so the cache is the only catalog source.
        entry = publish.hermes_entry("0.17.0", sha1)
        (self.home / "cache/plugin-catalog.json").write_text(json.dumps(
            {"generated_at": "2026-12-10T00:00:00+00:00", "entries": [entry]}))
        result = self.run_hermes("plugins", "search", "palimpsest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0.17.0", result.stdout)
        self.assertIn(sha1[:8], result.stdout)

        # Catalog repos must be https, so release pins are installed from a local
        # file:// fixture at the same exact commits (--ref) in the isolated home.
        source = f"file://{repo}#{publish.HERMES_SUBDIR}"
        installed = self.run_hermes("plugins", "install", source, "--ref", sha1,
                                    "--yes-deps", "--enable")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        plugin = self.home / "plugins/palimpsest"
        authority = plugin / "authority.json"
        authority.write_text(json.dumps({
            "endpoint": "http://127.0.0.1:15302/mcp", "namespace": "fixture/default",
            "workspace": "fixture", "read_token_file": str(self.tmp / "read.token")}))
        owned = {path: path.read_bytes() for path in (authority, self.home / "config.yaml")}
        self.assertIn('version: "0.17.0"', (plugin / "plugin.yaml").read_text())
        old_tree = {p.name: p.read_bytes() for p in plugin.iterdir() if p.is_file()}

        # Failure first: an unknown commit changes nothing.
        refused = self.run_hermes("plugins", "install", source, "--ref", "e" * 40, "--force",
                                  "--yes-deps", "--enable")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(old_tree, {p.name: p.read_bytes() for p in plugin.iterdir()
                                    if p.is_file()})

        updated = self.run_hermes("plugins", "install", source, "--ref", sha2, "--force",
                                  "--yes-deps", "--enable")
        self.assertEqual(updated.returncode, 0, updated.stdout + updated.stderr)
        self.assertIn('version: "0.17.1"', (plugin / "plugin.yaml").read_text())
        # Profile authority reference and provider selection are untouched.
        self.assertEqual(owned, {path: path.read_bytes() for path in owned})
        self.assertFalse((self.home / ".env").exists())


if __name__ == "__main__":
    unittest.main()
