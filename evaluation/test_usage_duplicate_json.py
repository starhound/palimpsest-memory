import json, os, tempfile, unittest
from pathlib import Path
from evaluation.replay_harness import Replay
from evaluation.test_replay_harness import Result

class DuplicateUsageKeyTests(unittest.TestCase):
    def test_usage_json_duplicate_keys_fail_episode(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); corpus=root/"episode.jsonl"; out=root/"out"
            corpus.write_text(json.dumps({"schema_version":"1.0.0","episode_id":"e","session_id":"s","turns":[{"turn_id":"t","role":"user","text":"hello"}]})+"\n")
            os.environ["PALIMPSEST_REPLAY_READ_ONLY"]="1"
            def runner(cmd, timeout, **kwargs):
                if "--usage-file" in cmd: Path(cmd[cmd.index("--usage-file")+1]).write_text('{"model":"safe","model":"forged","total_tokens":5}')
                return Result()
            summary=Replay(corpus,out,root,"baseline","/bin/sh",provider_cmd=["/bin/sh"],config_text="isolated",runner=runner).run()
            event=json.loads((out/"baseline.events.jsonl").read_text().splitlines()[0])
            self.assertEqual(summary["failed"],1)
            self.assertEqual(event["blockers"],["Hermes CLI usage evidence is malformed"])
            self.assertIsNone(event["metadata"]["usage"])
            os.environ.pop("PALIMPSEST_REPLAY_READ_ONLY",None)
