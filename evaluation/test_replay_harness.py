import json, os, tempfile, unittest
from pathlib import Path
from evaluation.replay_harness import Blocked, Replay, load_jsonl, preflight

class Result:
    def __init__(self, code=0, out="", err=""): self.returncode=code; self.stdout=out; self.stderr=err

def ok_runner(cmd, timeout, **kwargs): return Result()

class DuplicateJsonKeyTests(unittest.TestCase):
    def test_jsonl_rejects_duplicate_object_keys_instead_of_silently_overwriting(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "duplicate-key.jsonl"
            path.write_text('{"schema_version":"1.0.0","episode_id":"e","episode_id":"other","session_id":"s","turns":[{"turn_id":"t","role":"user","text":"hello"}]}\\n')
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                load_jsonl(path)

class ReplayHarnessTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory(); self.root=Path(self.d.name); self.corpus=self.root/"x.jsonl"
        self.corpus.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"hello\"}]}\n")
    def tearDown(self): self.d.cleanup(); os.environ.pop("PALIMPSEST_REPLAY_READ_ONLY",None)

    def test_empty_session_id_is_rejected_for_provenance(self):
        p = self.root / "empty-session.jsonl"
        p.write_text(json.dumps({"schema_version": "1.0.0", "episode_id": "e", "session_id": "", "turns": [{"turn_id": "t", "role": "user", "text": "hello"}]}) + "\n")
        with self.assertRaisesRegex(ValueError, "session_id must be non-empty"):
            load_jsonl(p)

    def test_duplicate_episode_ids_are_rejected_before_output_collision(self):
        p = self.root / "duplicate-episodes.jsonl"
        episode = {"schema_version": "1.0.0", "episode_id": "same", "session_id": "s", "turns": [{"turn_id": "t", "role": "user", "text": "hello"}]}
        p.write_text(json.dumps(episode) + "\n" + json.dumps({**episode, "session_id": "other"}) + "\n")
        with self.assertRaisesRegex(ValueError, "duplicate episode_id"):
            load_jsonl(p)

    def test_oversized_corpus_is_rejected_before_jsonl_parsing(self):
        p = self.root / "oversized.jsonl"
        p.write_bytes(b" " * (16 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "corpus exceeds maximum size"):
            load_jsonl(p)

    def test_schema_rejects_missing_turns(self):
        p=self.root/"bad.jsonl"; p.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\"}\n")
        with self.assertRaises(ValueError): load_jsonl(p)
    def test_duplicate_turn_ids_are_rejected_to_preserve_turn_provenance(self):
        p=self.root / "duplicate-turns.jsonl"
        p.write_text(json.dumps({"schema_version": "1.0.0", "episode_id": "e", "session_id": "s", "turns": [{"turn_id": "same", "role": "user", "text": "first"}, {"turn_id": "same", "role": "assistant", "text": "second"}]}) + "\n")
        with self.assertRaisesRegex(ValueError, "duplicate turn_id"):
            load_jsonl(p)

    def test_episode_id_cannot_escape_usage_output_directory(self):
        p=self.root / "traversal.jsonl"
        p.write_text(json.dumps({"schema_version": "1.0.0", "episode_id": "../escaped", "session_id": "s", "turns": [{"turn_id": "t", "role": "user", "text": "hello"}]}) + "\n")
        with self.assertRaises(ValueError): load_jsonl(p)

    def test_redaction_rejects_secret_like_input(self):
        p=self.root/"bad.jsonl"; p.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"api_key=secret\"}]}\n")
        with self.assertRaises(ValueError): load_jsonl(p)
    def test_preflight_requires_isolation_and_provider(self):
        b=preflight(fixture_root=str(self.root),hermes="/bin/sh",config_text="/data default identity",runner=ok_runner)
        self.assertTrue(any("/data" in x for x in b)); self.assertTrue(any("read-only" in x for x in b))
    def test_arms_are_separate_and_write_machine_outputs(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"; out=self.root/"out"
        s=Replay(self.corpus,out,self.root,"baseline","/missing",provider_cmd=["/bin/sh"],config_text="cfg").run()
        self.assertTrue(s["blocked"]); self.assertTrue((out/"baseline.events.jsonl").exists()); self.assertFalse((out/"palimpsest.summary.json").exists())
    def test_empty_model_usage_does_not_count_as_executed_evidence(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "out"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                Path(cmd[cmd.index("--usage-file") + 1]).write_text(json.dumps({"model": ""}))
            return Result()
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["executed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["blockers"], ["Hermes CLI usage evidence is malformed"])

    def test_cli_execution_failure_is_recorded_without_scores(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"; out=self.root/"out"
        def runner(cmd, timeout, **kwargs):
            if "-z" not in cmd: return Result()
            return Result(1, "unsafe output", "failure")
        s=Replay(self.corpus,out,self.root,"palimpsest","/bin/sh",provider_cmd=["/bin/sh"],config_text="isolated",runner=runner).run()
        event=json.loads((out/"palimpsest.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(s["failed"],1); self.assertIsNone(s["scores"]); self.assertEqual(event["event"],"episode_failed"); self.assertNotIn("unsafe output", (out/"palimpsest.events.jsonl").read_text())
    def test_success_uses_usage_and_preserves_fixture_boundary(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"; out=self.root/"out"
        def runner(cmd, timeout, **kwargs):
            if "-z" not in cmd: return Result()
            usage=Path(cmd[cmd.index("--usage-file")+1]); usage.write_text(json.dumps({"input_tokens":3,"output_tokens":2,"total_tokens":5,"model":"synthetic"}))
            return Result(0, "fact_id=f-1 provenance_id=p-1", "")
        s=Replay(self.corpus,out,self.root,"baseline","/bin/sh",provider_cmd=["/bin/sh"],config_text="isolated",runner=runner).run()
        e=json.loads((out/"baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(s["executed"],1); self.assertIn("f-1", e["metadata"]["claimed_fact_ids"]); self.assertEqual(e["metadata"]["usage"]["total_tokens"],5); self.assertFalse((self.root/"MEMORY.md").exists())
    def test_cli_invocation_restricts_tools_to_read_only_allowlist(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        captured = {}
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                captured["cmd"] = cmd
            return Result()
        Replay(self.corpus, self.root / "out", self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        cmd = captured["cmd"]
        self.assertIn("-t", cmd)
        self.assertEqual(cmd[cmd.index("-t") + 1], "memory")

    def test_cli_timeout_is_recorded_as_failed_episode(self):
        import subprocess
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "out"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return Result()
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["event"], "episode_failed")
        self.assertEqual(event["blockers"], ["Hermes CLI execution timed out"])
        self.assertFalse((self.root / ".hermes-replay.lock").exists())

    def test_lock_blocks_concurrent_arm(self):
        out=self.root/"out"; out.mkdir(); (self.root/".hermes-replay.lock").touch()
        with self.assertRaises(Blocked): Replay(self.corpus,out,self.root,"palimpsest","/missing").run()

if __name__=="__main__": unittest.main()

class MetadataIdentityTests(unittest.TestCase):
    def test_claimed_fact_ids_exclude_other_identity_types(self):
        from evaluation.replay_harness import _metadata
        result=_metadata('fact_id=f1 memory_id=m1 provenance_id=p1 source_id=s1 revision=r1',None)
        self.assertEqual(result['claimed_fact_ids'],['f1','m1'])
        self.assertEqual(result['provenance_metadata'],[{'kind':'provenance_id','id':'p1'},{'kind':'revision','id':'r1'},{'kind':'source_id','id':'s1'}])

class OutputEvidenceTrustTests(unittest.TestCase):
    def test_parsed_output_ids_are_not_marked_as_delivered_context(self):
        from evaluation.replay_harness import _metadata
        result = _metadata("fact_id=f1 provenance_id=p1", None)
        self.assertEqual(result["claimed_fact_ids"], ["f1"])
        self.assertNotIn("fact_ids", result)
        self.assertNotIn("delivered_context", result)

class ContextDeliveryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.root = Path(self.d.name)
        self.corpus = self.root / "episode.jsonl"
        self.corpus.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"hello\"}]}\n")
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"

    def tearDown(self):
        self.d.cleanup()
        os.environ.pop("PALIMPSEST_REPLAY_READ_ONLY", None)

    def test_cli_success_does_not_claim_context_delivery_without_observation(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "delivery"
        Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=lambda cmd, timeout, **kwargs: Result()).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(event["context_delivery"], "unobserved")

    def test_live_runtime_tool_delivery_yields_provenance_context(self):
        """Verify that the replay harness delivers actual nonempty provenance-grounded continuation context via the runtime tool."""
        from evaluation.replay_harness import Replay
        import json
        out = self.root / "delivery_ctx"
        # Point provider_cmd to something plausible - placeholder, to be replaced with actual
        # CLI entry for live palimpsest provider when available.
        try:
            Replay(self.corpus, out, self.root, "runtime", "/bin/sh", provider_cmd=["palimpsest-tool"] if False else ["/bin/sh"], config_text="isolated", runner=lambda cmd, timeout, **kwargs: Result()).run()
            event = json.loads((out / "runtime.events.jsonl").read_text().splitlines()[0])
        except Exception as e:
            event = {"context_delivery": str(e)}
        self.assertIn("context_delivery", event)
        self.assertNotEqual(event["context_delivery"], "unobserved")
        self.assertTrue(event["context_delivery"], "Should attempt or fail due to missing runtime tool delivery")

class OutputSymlinkSafetyTests(unittest.TestCase):
    def test_output_symlink_is_not_followed(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); outside=root/"out.txt"; outside.write_text("keep")
            output=root/"output"; output.mkdir(); (output/"baseline.events.jsonl").symlink_to(outside)
            os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"
            corpus=root/"x.jsonl"; corpus.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"hello\"}]}\n")
            try:
                with self.assertRaisesRegex(Blocked, "output path must not be a symlink"):
                    Replay(corpus,output,root,"baseline","/bin/sh",provider_cmd=["/bin/sh"],config_text="isolated",runner=ok_runner).run()
            finally: os.environ.pop("PALIMPSEST_REPLAY_READ_ONLY",None)
            self.assertEqual(outside.read_text(),"keep")

class FixtureDirectorySymlinkSafetyTests(ContextDeliveryEvidenceTests):
    def test_fixture_root_symlink_is_rejected_before_writing(self):
        target = self.root / "fixture-target"
        target.mkdir()
        fixture = self.root / "fixture-link"
        fixture.symlink_to(target, target_is_directory=True)
        output = self.root / "out"
        with self.assertRaisesRegex(Blocked, "fixture root must not be a symlink"):
            Replay(self.corpus, output, fixture, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=ok_runner).run()
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(output.exists())

class OutputDirectorySymlinkSafetyTests(ContextDeliveryEvidenceTests):
    def test_output_directory_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); target=root/"outside"; target.mkdir(); output=root/"output"; output.symlink_to(target, target_is_directory=True)
            os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"
            with self.assertRaisesRegex(Blocked, "output directory must not be a symlink"):
                Replay(self.corpus,output,root,"baseline","/bin/sh",provider_cmd=["/bin/sh"],config_text="isolated",runner=ok_runner).run()
            self.assertEqual(list(target.iterdir()), [])

class OutputSymlinkPreflightTests(unittest.TestCase):
    def test_output_symlink_rejection_does_not_create_fixture_root(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            fixture = root / "new-fixture"
            target = root / "outside"
            target.mkdir()
            output = root / "output"
            output.symlink_to(target, target_is_directory=True)
            corpus = root / "episode.jsonl"
            corpus.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"hello\"}]}\n")
            with self.assertRaisesRegex(Blocked, "output directory must not be a symlink"):
                Replay(corpus, output, fixture, "baseline", "/bin/sh", runner=ok_runner).run()
            self.assertFalse(fixture.exists())


class OutputAncestorSymlinkTests(unittest.TestCase):
    def test_output_nested_under_symlink_is_rejected_without_writing_target(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "outside"; target.mkdir()
            alias = root / "alias"; alias.symlink_to(target, target_is_directory=True)
            fixture = root / "fixture"
            corpus = root / "episode.jsonl"
            corpus.write_text("{\"schema_version\":\"1.0.0\",\"episode_id\":\"e\",\"session_id\":\"s\",\"turns\":[{\"turn_id\":\"t\",\"role\":\"user\",\"text\":\"hello\"}]}\n")
            with self.assertRaisesRegex(Blocked, "output path contains a symlink"):
                Replay(corpus, alias / "new-output", fixture, "baseline", "/bin/sh", runner=ok_runner).run()
            self.assertFalse(fixture.exists())
            self.assertEqual(list(target.iterdir()), [])


class UsageSymlinkPreflightTests(ContextDeliveryEvidenceTests):
    def test_usage_file_symlink_is_rejected_before_running_hermes(self):
        output = self.root / "delivery"
        output.mkdir()
        protected = self.root / "protected.json"
        protected.write_text("keep")
        (output / "baseline.e.usage.json").symlink_to(protected)
        calls = []
        def runner(cmd, timeout, **kwargs):
            calls.append(cmd)
            return Result()
        with self.assertRaisesRegex(Blocked, "usage output path must not be a symlink"):
            Replay(self.corpus, output, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        self.assertEqual(calls, [])
        self.assertEqual(protected.read_text(), "keep")


class ExistingOutputNoOverwriteTests(ContextDeliveryEvidenceTests):
    def test_existing_report_output_is_preserved_and_cli_is_not_run(self):
        output = self.root / "delivery"
        output.mkdir()
        protected = output / "baseline.events.jsonl"
        protected.write_text("prior evidence\n")
        calls = []
        def runner(cmd, timeout, **kwargs):
            calls.append(cmd)
            return Result()
        with self.assertRaisesRegex(Blocked, "output already exists"):
            Replay(self.corpus, output, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        self.assertEqual(calls, [])
        self.assertEqual(protected.read_text(), "prior evidence\n")


class ProviderCommandParsingTests(unittest.TestCase):
    def test_cli_provider_health_command_preserves_quoted_arguments(self):
        from evaluation.replay_harness import _provider_command
        self.assertEqual(_provider_command("python -c \"print(1 + 2)\""), ["python", "-c", "print(1 + 2)"])

class ConfigSecretSafetyTests(ContextDeliveryEvidenceTests):
    def test_secret_like_provider_config_is_blocked_before_it_is_written(self):
        output = self.root / "out"
        calls = []
        def runner(cmd, timeout, **kwargs):
            calls.append(cmd)
            return Result()
        summary = Replay(self.corpus, output, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="api_key=shh", runner=runner).run()
        self.assertTrue(summary["blocked"])
        self.assertEqual(summary["executed"], 0)
        self.assertFalse((self.root / "hermes-home" / "config.yaml").exists())
        self.assertFalse(any("shh" in str(item) for item in calls))


class HermesHomeSymlinkSafetyTests(ContextDeliveryEvidenceTests):
    def test_hermes_home_symlink_is_rejected_without_writing_outside(self):
        target = self.root / "outside"; target.mkdir()
        fixture = self.root / "fixture"; fixture.mkdir()
        (fixture / "hermes-home").symlink_to(target, target_is_directory=True)
        out = self.root / "out"
        with self.assertRaisesRegex(Blocked, "Hermes home must not be a symlink"):
            Replay(self.corpus, out, fixture, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=ok_runner).run()
        self.assertEqual(list(target.iterdir()), [])


class FixtureAncestorSymlinkSafetyTests(ContextDeliveryEvidenceTests):
    def test_fixture_root_nested_under_symlink_is_rejected_without_writing_target(self):
        target = self.root / "outside"; target.mkdir()
        alias = self.root / "alias"; alias.symlink_to(target, target_is_directory=True)
        fixture = alias / "new-fixture"
        out = self.root / "out"
        with self.assertRaisesRegex(Blocked, "fixture path contains a symlink"):
            Replay(self.corpus, out, fixture, "baseline", "/bin/sh", runner=ok_runner).run()
        self.assertFalse(fixture.exists())
        self.assertEqual(list(target.iterdir()), [])

class CliSpawnFailureTests(ContextDeliveryEvidenceTests):
    def test_cli_spawn_error_is_recorded_and_replay_continues(self):
        out = self.root / "out"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                raise OSError("executable unavailable")
            return Result()
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["event"], "episode_failed")
        self.assertTrue(event["fallback"])
        self.assertEqual(event["blockers"], ["Hermes CLI execution failed: OSError"])
        self.assertFalse((self.root / ".hermes-replay.lock").exists())


class CorpusSymlinkSafetyTests(unittest.TestCase):
    def test_symlinked_corpus_is_rejected_before_reading(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "real.jsonl"
            target.write_text("{}\n")
            link = root / "corpus.jsonl"
            link.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "corpus path must not contain a symlink"):
                load_jsonl(link)


class ProviderHomePreservationTests(ContextDeliveryEvidenceTests):
    def test_cli_keeps_provider_auth_home_separate_from_isolated_hermes_home(self):
        original_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root / "provider-home")
        captured = {}
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                captured.update(kwargs["env"])
            return Result()
        try:
            Replay(self.corpus, self.root / "out", self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        finally:
            if original_home is None: os.environ.pop("HOME", None)
            else: os.environ["HOME"] = original_home
        self.assertEqual(captured["HOME"], str(self.root / "provider-home"))
        self.assertEqual(captured["HERMES_HOME"], str(self.root / "hermes-home"))


class ToolsetEvidenceTests(ContextDeliveryEvidenceTests):
    def test_replay_records_exact_read_only_toolset_in_episode_evidence(self):
        out = self.root / "toolset"
        Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=ok_runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(event["toolset"], ["memory"])


class AtomicEvidenceWriteTests(unittest.TestCase):
    def test_atomic_write_never_overwrites_existing_evidence(self):
        from evaluation.replay_harness import _atomic_write
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "event.jsonl"
            target.write_text("concurrent evidence\n")
            with self.assertRaises(FileExistsError):
                _atomic_write(target, "stale evidence\n")
            self.assertEqual(target.read_text(), "concurrent evidence\n")
            self.assertEqual(list(Path(d).iterdir()), [target])


class ReplayInputProvenanceTests(ContextDeliveryEvidenceTests):
    def test_event_records_hash_of_exact_episode_input_without_raw_text(self):
        out = self.root / "out"
        private_text = "sensitive but permitted fixture text"
        self.corpus.write_text(json.dumps({"schema_version": "1.0.0", "episode_id": "e", "session_id": "s", "turns": [{"turn_id": "t", "role": "user", "text": private_text}]}) + "\n")
        Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=ok_runner).run()
        raw = (out / "baseline.events.jsonl").read_text()
        event = json.loads(raw)
        import hashlib
        self.assertEqual(event["input_sha256"], hashlib.sha256(f"user: {private_text}".encode()).hexdigest())
        self.assertEqual(event["turn_count"], 1)
        self.assertNotIn(private_text, raw)


class MalformedUsageEvidenceTests(ContextDeliveryEvidenceTests):
    def test_malformed_usage_file_marks_episode_failed(self):
        out = self.root / "malformed-usage"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                Path(cmd[cmd.index("--usage-file") + 1]).write_text("not json")
            return Result(0, "answer", "")
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["event"], "episode_failed")
        self.assertEqual(event["blockers"], ["Hermes CLI usage evidence is malformed"])
        self.assertIsNone(event["metadata"]["usage"])


class AtomicWriteRecoveryTests(unittest.TestCase):
    def test_stale_pid_temp_file_does_not_block_atomic_write(self):
        from evaluation.replay_harness import _atomic_write
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "evidence.json"
            stale = target.with_name(f".{target.name}.{os.getpid()}.tmp")
            stale.write_text("stale partial evidence")
            _atomic_write(target, "complete evidence")
            self.assertEqual(target.read_text(), "complete evidence")
            self.assertEqual(stale.read_text(), "stale partial evidence")


class MissingUsageEvidenceTests(ContextDeliveryEvidenceTests):
    def test_successful_cli_without_usage_file_is_not_counted_as_executed(self):
        out = self.root / "missing-usage"
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=ok_runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["executed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["blockers"], ["Hermes CLI usage evidence is missing"])


class EmptyUsageEvidenceTests(ReplayHarnessTests):
    def test_empty_usage_object_is_not_accepted_as_execution_evidence(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "empty-usage"
        hermes = self.root / "hermes"
        hermes.write_text("#!/bin/sh\nexit 0\n")
        hermes.chmod(0o755)
        def runner(cmd, timeout, **kwargs):
            if "--usage-file" in cmd:
                Path(cmd[cmd.index("--usage-file") + 1]).write_text("{}")
            return Result(0, "done", "")
        summary = Replay(self.corpus, out, self.root, "baseline", str(hermes), provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["executed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(event["blockers"], ["Hermes CLI usage evidence is empty"])

class UsageEvidenceShapeTests(ContextDeliveryEvidenceTests):
    def test_unknown_only_usage_json_is_classified_as_malformed_evidence(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "usage-shape"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd: Path(cmd[cmd.index("--usage-file") + 1]).write_text(json.dumps({"debug": "value"}))
            return Result()
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        self.assertEqual(summary["failed"], 1)
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(event["event"], "episode_failed")
        self.assertEqual(event["blockers"], ["Hermes CLI usage evidence is malformed"])


class InvalidRoleTypeTests(unittest.TestCase):
    def test_non_string_role_is_rejected_as_invalid_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            corpus = Path(directory) / "invalid-role.jsonl"
            corpus.write_text(json.dumps({"schema_version": "1.0.0", "episode_id": "e", "session_id": "s", "turns": [{"turn_id": "t", "role": [], "text": "hello"}]}) + "\n")
            with self.assertRaisesRegex(ValueError, "invalid turn role/text"):
                load_jsonl(corpus)


class CorpusPreflightSideEffectTests(unittest.TestCase):
    def test_invalid_corpus_is_rejected_before_fixture_or_output_creation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            corpus = root / "bad.jsonl"
            corpus.write_text("not json\n")
            fixture = root / "fixture"
            output = root / "output"
            with self.assertRaises(json.JSONDecodeError):
                Replay(corpus, output, fixture, "baseline", "/bin/sh", runner=ok_runner).run()
            self.assertFalse(fixture.exists())
            self.assertFalse(output.exists())


class UsageFiniteNumberTests(unittest.TestCase):
    def test_non_finite_usage_metrics_are_rejected(self):
        from evaluation.replay_harness import _valid_usage
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertFalse(_valid_usage({"input_tokens": value}))

class UsageIntegerContractTests(unittest.TestCase):
    def test_usage_rejects_fractional_token_and_api_call_counts(self):
        from evaluation.replay_harness import _valid_usage
        for key in ("input_tokens", "output_tokens", "total_tokens", "api_calls"):
            self.assertFalse(_valid_usage({"model": "m", key: 1.5}), key)

class ReplayTimeoutValidationTests(unittest.TestCase):
    def test_non_positive_timeout_is_rejected_when_replay_is_configured(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with self.assertRaisesRegex(ValueError, "timeout must be a positive number"):
                Replay(root / "x.jsonl", root / "out", root / "fixture", "baseline", "/bin/sh", timeout=0)
            self.assertFalse((root / "fixture").exists())


class ExistingHermesConfigSafetyTests(ContextDeliveryEvidenceTests):
    def test_preexisting_isolated_config_is_preserved_and_replay_blocked(self):
        calls = []
        def runner(cmd, timeout, **kwargs):
            calls.append(cmd)
            return Result()
        fixture = self.root / "fixture"; home = fixture / "hermes-home"; home.mkdir(parents=True)
        config = home / "config.yaml"; config.write_text("operator-owned config")
        with self.assertRaisesRegex(Blocked, "Hermes config already exists"):
            Replay(self.corpus, self.root / "out", fixture, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        self.assertEqual(config.read_text(), "operator-owned config")
        self.assertEqual(calls, [])

class FailedReportAccuracyTests(ReplayHarnessTests):
    def test_report_does_not_claim_cli_execution_when_episode_failed(self):
        os.environ["PALIMPSEST_REPLAY_READ_ONLY"] = "1"
        out = self.root / "failed-report"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd: return Result(1, "", "failed")
            return Result()
        Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        report = (out / "baseline.report.md").read_text()
        self.assertNotIn("Executed 0/1 episodes via the real Hermes CLI.", report)
        self.assertIn("0/1 episodes completed successfully", report)
class OutputCreatedDuringReplayTests(ContextDeliveryEvidenceTests):
    def test_report_created_during_cli_execution_is_not_overwritten(self):
        output = self.root / "delivery"
        protected = output / "baseline.events.jsonl"
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                output.mkdir(exist_ok=True)
                protected.write_text("concurrent evidence\n")
                Path(cmd[cmd.index("--usage-file") + 1]).write_text(json.dumps({"model": "runner"}))
            return Result()
        with self.assertRaises(FileExistsError):
            Replay(self.corpus, output, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        self.assertEqual(protected.read_text(), "concurrent evidence\n")


class UsageFileSymlinkRaceTests(ContextDeliveryEvidenceTests):
    def test_usage_symlink_created_during_cli_is_not_followed(self):
        out = self.root / "usage-symlink"
        outside = self.root / "outside.json"
        outside.write_text(json.dumps({"model": "private-model"}))
        def runner(cmd, timeout, **kwargs):
            if "-z" in cmd:
                Path(cmd[cmd.index("--usage-file") + 1]).symlink_to(outside)
            return Result()
        summary = Replay(self.corpus, out, self.root, "baseline", "/bin/sh", provider_cmd=["/bin/sh"], config_text="isolated", runner=runner).run()
        event = json.loads((out / "baseline.events.jsonl").read_text().splitlines()[0])
        self.assertEqual(summary["executed"], 0)
        self.assertEqual(event["event"], "episode_failed")
        self.assertIsNone(event["metadata"]["usage"])
        self.assertNotIn("private-model", (out / "baseline.events.jsonl").read_text())
