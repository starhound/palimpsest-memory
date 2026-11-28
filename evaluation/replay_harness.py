"""Fail-closed, privacy-safe Hermes CLI replay harness."""
from __future__ import annotations
import argparse, hashlib, json, math, os, re, shlex, subprocess, sys, tempfile, time
from dataclasses import dataclass
from pathlib import Path

SECRET = re.compile(r"(?i)(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|bearer\s+[A-Za-z0-9._-]+|password\s*[:=]|api[_-]?key\s*[:=])")
ID_RE = re.compile(r"(?i)\b(fact_id|memory_id|provenance_id|source_id|revision)\s*[:=]\s*[\"']?([A-Za-z0-9._:-]+)")
REQUIRED = {"schema_version", "episode_id", "session_id", "turns"}
TURN_REQUIRED = {"turn_id", "role", "text"}
MAX_CORPUS_BYTES = 16 * 1024 * 1024
REPLAY_TOOLSET = ("memory",)
class Blocked(RuntimeError): pass

def _atomic_write(path: Path, content: str) -> None:
    path = Path(path)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        temporary.unlink()
    finally:
        temporary.unlink(missing_ok=True)

def digest(path: Path) -> str:
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(65536), b""): h.update(b)
    return h.hexdigest()

def redact(value):
    if isinstance(value, dict): return {k: redact(v) for k,v in value.items()}
    if isinstance(value, list): return [redact(v) for v in value]
    return SECRET.sub("[REDACTED]", value) if isinstance(value, str) else value

def validate_episode(ep, line=1):
    if not isinstance(ep, dict) or not REQUIRED <= ep.keys(): raise ValueError(f"line {line}: missing episode fields")
    if ep["schema_version"] != "1.0.0": raise ValueError(f"line {line}: unsupported schema version")
    if not isinstance(ep["episode_id"], str) or not isinstance(ep["session_id"], str): raise ValueError(f"line {line}: ids must be strings")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", ep["episode_id"]): raise ValueError(f"line {line}: episode_id must be a safe filename token")
    if not ep["session_id"].strip(): raise ValueError(f"line {line}: session_id must be non-empty")
    if not isinstance(ep["turns"], list) or not ep["turns"]: raise ValueError(f"line {line}: turns must be non-empty list")
    turn_ids=set()
    for t in ep["turns"]:
        if not isinstance(t, dict) or not TURN_REQUIRED <= t.keys(): raise ValueError(f"line {line}: invalid turn")
        if not isinstance(t["turn_id"], str) or not t["turn_id"]: raise ValueError(f"line {line}: invalid turn_id")
        if t["turn_id"] in turn_ids: raise ValueError(f"line {line}: duplicate turn_id")
        turn_ids.add(t["turn_id"])
        if not isinstance(t["role"], str) or t["role"] not in {"user","assistant","tool"} or not isinstance(t["text"], str): raise ValueError(f"line {line}: invalid turn role/text")
        if SECRET.search(t["text"]): raise ValueError(f"line {line}: secret-like text must be redacted before persistence")
    return redact(ep)

def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result

def load_jsonl(path: Path):
    if _has_symlink_component(path):
        raise ValueError("corpus path must not contain a symlink")
    if path.suffix != ".jsonl": raise ValueError("corpus must be versioned JSONL (.jsonl)")
    if path.stat().st_size > MAX_CORPUS_BYTES: raise ValueError("corpus exceeds maximum size")
    rows=[validate_episode(json.loads(line, object_pairs_hook=_reject_duplicate_json_keys), n) for n,line in enumerate(path.read_text().splitlines(),1) if line.strip()]
    if not rows: raise ValueError("corpus is empty")
    episode_ids = [row["episode_id"] for row in rows]
    if len(episode_ids) != len(set(episode_ids)): raise ValueError("corpus contains duplicate episode_id")
    return rows

def _run(cmd, timeout=10, **kwargs): return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False, **kwargs)

def _provider_command(command):
    return shlex.split(command) if isinstance(command, str) else command

def preflight(*, fixture_root=None, hermes=None, provider_cmd=None, config_text="", runner=_run):
    blockers=[]; hermes=hermes or os.environ.get('HERMES_BIN', shutil.which('hermes') or 'hermes')
    if not (os.path.isfile(hermes) and os.access(hermes, os.X_OK)): blockers.append(f"Hermes executable unavailable: {hermes}")
    if not fixture_root: blockers.append("disposable fixture root is required")
    else:
        p=Path(fixture_root)
        if not p.is_absolute(): blockers.append("fixture root must be absolute")
        elif not p.exists(): blockers.append("fixture root does not exist")
    if os.environ.get("PALIMPSEST_REPLAY_READ_ONLY") != "1": blockers.append("read-only toolset acknowledgement required (PALIMPSEST_REPLAY_READ_ONLY=1)")
    if not config_text: blockers.append("provider configuration snapshot is required")
    low=config_text.lower()
    if SECRET.search(config_text): blockers.append("provider configuration contains secret-like material; use an external secret source")
    if "/data" in low: blockers.append("provider hardcodes /data; isolation parameterization required")
    if "default" in low and "identity" in low: blockers.append("provider default identity is not isolated")
    if "cloud-hermes" in low or "default namespace" in low: blockers.append("cloud-hermes/default namespace is not isolated")
    if os.path.isfile(hermes) and os.access(hermes, os.X_OK):
        try:
            health=runner([hermes,"status"],10)
            if health.returncode != 0: blockers.append("Hermes CLI status failed")
        except Exception as e: blockers.append(f"Hermes CLI status unavailable: {type(e).__name__}")
    cmd=provider_cmd or os.environ.get("PALIMPSEST_REPLAY_PROVIDER_HEALTH_CMD")
    if cmd:
        try:
            result=runner(_provider_command(cmd),10)
            if result.returncode != 0: blockers.append("provider discovery/health command failed")
        except Exception as e: blockers.append(f"provider discovery unavailable: {type(e).__name__}")
    else: blockers.append("provider discovery command is not configured")
    return blockers

def _input_metadata(ep):
    prompt = "\n".join(f"{t['role']}: {t['text']}" for t in ep["turns"])
    return {"input_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "turn_count": len(ep["turns"])}

def _valid_usage(usage):
    if not isinstance(usage, dict) or not any(k in usage for k in ("model", "provider", "input_tokens", "output_tokens", "total_tokens", "api_calls", "estimated_cost")):
        return False
    for key in ("model", "provider"):
        if key in usage and (not isinstance(usage[key], str) or not usage[key].strip()):
            return False
    for key in ("input_tokens", "output_tokens", "total_tokens", "api_calls", "estimated_cost"):
        if key in usage:
            value = usage[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                return False
            if key in {"input_tokens", "output_tokens", "total_tokens", "api_calls"} and not isinstance(value, int):
                return False
    return True

def _metadata(stdout, usage):
    text=stdout or ""; matches={(kind.lower(),value) for kind,value in ID_RE.findall(text)}; ids=sorted({value for kind,value in matches if kind in {"fact_id","memory_id"}})
    meta={"output_sha256":hashlib.sha256(text.encode()).hexdigest(),"output_bytes":len(text.encode()),"claimed_fact_ids":ids,"provenance_metadata":[{"kind":kind,"id":value} for kind,value in sorted(matches) if kind not in {"fact_id","memory_id"}]}
    meta["usage"]=({k:usage[k] for k in ("model","provider","input_tokens","output_tokens","total_tokens","api_calls","estimated_cost") if k in usage} if isinstance(usage, dict) else None)
    return meta

def _has_symlink_component(path):
    path = Path(os.path.abspath(path))
    return any(part.is_symlink() for part in (path, *path.parents))


@dataclass
class Replay:
    corpus: Path; output: Path; fixture_root: Path; arm: str; hermes: str
    provider_cmd: list[str] | None = None; config_text: str = ""; timeout: int = 120; runner: object = _run
    def __post_init__(self):
        if isinstance(self.timeout, bool) or not isinstance(self.timeout, (int, float)) or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be a positive number")

    def _cli(self, ep, usage_path, env):
        prompt="\n".join(f"{t['role']}: {t['text']}" for t in ep["turns"])
        return self.runner([self.hermes,"-t",",".join(REPLAY_TOOLSET),"-z",prompt,"--usage-file",str(usage_path),"--no-restore-cwd","--ignore-rules","--source","evaluation"], self.timeout, env=env, cwd=str(self.fixture_root))
    def run(self):
        if self.arm not in {"baseline","palimpsest"}: raise Blocked("unknown arm")
        if self.fixture_root.is_symlink(): raise Blocked("fixture root must not be a symlink")
        if _has_symlink_component(self.fixture_root): raise Blocked("fixture path contains a symlink")
        if self.output.is_symlink(): raise Blocked("output directory must not be a symlink")
        if _has_symlink_component(self.output): raise Blocked("output path contains a symlink")
        rows=load_jsonl(self.corpus)
        lock=self.fixture_root/".hermes-replay.lock"; self.fixture_root.mkdir(parents=True,exist_ok=True)
        self.output.mkdir(parents=True,exist_ok=True)
        try: fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
        except FileExistsError: raise Blocked("another replay arm is active; arms never run concurrently")
        try:
            usage_paths=[self.output/f"{self.arm}.{ep['episode_id']}.usage.json" for ep in rows]
            if any(path.is_symlink() for path in usage_paths): raise Blocked("usage output path must not be a symlink")
            report_paths = usage_paths + [self.output / f"{self.arm}.{suffix}" for suffix in ("events.jsonl", "summary.json", "report.md")]
            if any(path.is_symlink() for path in report_paths): raise Blocked("output path must not be a symlink")
            if any(path.exists() for path in report_paths): raise Blocked("output already exists; refusing to overwrite prior evidence")
            events=[]; started=time.time(); home=self.fixture_root/"hermes-home"; isolated_home=self.fixture_root/"home"
            if home.is_symlink() or isolated_home.is_symlink(): raise Blocked("Hermes home must not be a symlink")
            home.mkdir(exist_ok=True)
            hermes_config=home/"config.yaml"
            if hermes_config.exists(): raise Blocked("Hermes config already exists in isolated home")
            blockers=preflight(fixture_root=self.fixture_root,hermes=self.hermes,provider_cmd=self.provider_cmd,config_text=self.config_text,runner=self.runner)
            if self.config_text and not blockers: hermes_config.write_text(self.config_text)
            env=os.environ.copy(); env.update({"HERMES_HOME":str(home),"PALIMPSEST_REPLAY_ARM":self.arm,"PALIMPSEST_REPLAY_READ_ONLY":"1"})
            for ep in rows:
                base={"event":"episode_blocked","arm":self.arm,"episode_id":ep["episode_id"],"context_delivery":"unobserved",**_input_metadata(ep),"toolset":list(REPLAY_TOOLSET),"session_id_hash":hashlib.sha256(ep["session_id"].encode()).hexdigest(),"model":None,"provider":None,"tokens":None,"latency_ms":None,"fallback":bool(blockers),"blockers":blockers}
                if not blockers:
                    usage_path=self.output/f"{self.arm}.{ep['episode_id']}.usage.json"; t=time.time()
                    try:
                        result=self._cli(ep,usage_path,env)
                    except subprocess.TimeoutExpired:
                        latency=round((time.time()-t)*1000,2)
                        base.update({"event":"episode_failed","latency_ms":latency,"returncode":None,"stderr_sha256":hashlib.sha256(b"Hermes CLI execution timed out").hexdigest(),"metadata":_metadata("",None),"fallback":True,"blockers":["Hermes CLI execution timed out"]})
                        events.append(redact(base))
                        continue
                    except OSError as exc:
                        latency=round((time.time()-t)*1000,2)
                        failure=f"Hermes CLI execution failed: {type(exc).__name__}"
                        base.update({"event":"episode_failed","latency_ms":latency,"returncode":None,"stderr_sha256":hashlib.sha256(failure.encode()).hexdigest(),"metadata":_metadata("",None),"fallback":True,"blockers":[failure]})
                        events.append(redact(base))
                        continue
                    latency=round((time.time()-t)*1000,2)
                    usage=None
                    malformed_usage=False
                    empty_usage=False
                    missing_usage=not usage_path.exists()
                    if not missing_usage:
                        try:
                            if _has_symlink_component(usage_path):
                                malformed_usage = True
                            else:
                                usage=json.loads(usage_path.read_text(), object_pairs_hook=_reject_duplicate_json_keys)
                            if not isinstance(usage, dict): malformed_usage=True
                            elif not usage: empty_usage=True
                            elif not _valid_usage(usage): malformed_usage=True
                        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
                            malformed_usage=True
                    succeeded=result.returncode==0 and not malformed_usage and not missing_usage and not empty_usage
                    failure=(["Hermes CLI usage evidence is missing"] if missing_usage else (["Hermes CLI usage evidence is malformed"] if malformed_usage else (["Hermes CLI usage evidence is empty"] if empty_usage else ([] if result.returncode==0 else ["Hermes CLI execution failed"]))))
                    base.update({"event":"episode_completed" if succeeded else "episode_failed","latency_ms":latency,"returncode":result.returncode,"stderr_sha256":hashlib.sha256((result.stderr or "").encode()).hexdigest(),"metadata":_metadata(result.stdout,usage if not malformed_usage else None),"fallback":not succeeded,"blockers":failure})
                events.append(redact(base))
            executed=sum(e["event"]=="episode_completed" for e in events); failed=sum(e["event"]=="episode_failed" for e in events)
            summary={"schema_version":"1.0.0","arm":self.arm,"corpus_sha256":digest(self.corpus),"config_sha256":hashlib.sha256(self.config_text.encode()).hexdigest(),"hermes_sha256":digest(Path(self.hermes)) if Path(self.hermes).is_file() else None,"session_ids_hashed":True,"episodes":len(rows),"executed":executed,"failed":failed,"blocked":bool(blockers),"blockers":blockers,"elapsed_ms":round((time.time()-started)*1000,2),"scores":None,"side_effect_policy":"read-only; disposable HOME/HERMES_HOME; no semantic score"}
            for name in (f"{self.arm}.events.jsonl",f"{self.arm}.summary.json",f"{self.arm}.report.md"):
                if (self.output/name).is_symlink(): raise Blocked("replay output path must not be a symlink")
            _atomic_write(self.output/f"{self.arm}.events.jsonl", "".join(json.dumps(e,sort_keys=True)+"\n" for e in events))
            _atomic_write(self.output/f"{self.arm}.summary.json", json.dumps(summary,indent=2,sort_keys=True)+"\n")
            _atomic_write(self.output/f"{self.arm}.report.md", "# Hermes replay report\n\n"+("Blocked before execution.\n" if blockers else f"{executed}/{len(rows)} episodes completed successfully; {failed} failed via the real Hermes CLI.\n")+"\nSemantic scoring is intentionally unavailable; this is runtime plumbing only.\n\n## Blockers\n"+"\n".join(f"- {b}" for b in blockers)+"\n")
            return summary
        finally: os.close(fd); lock.unlink(missing_ok=True)

def main(argv=None):
    p=argparse.ArgumentParser(); p.add_argument("--corpus",type=Path,required=True); p.add_argument("--output",type=Path,required=True); p.add_argument("--fixture-root",type=Path,required=True); p.add_argument("--arm",required=True,choices=["baseline","palimpsest"]); p.add_argument("--hermes",default=os.environ.get('HERMES_BIN', shutil.which('hermes') or 'hermes')); p.add_argument("--provider-health",nargs="+"); p.add_argument("--provider-config",type=Path); a=p.parse_args(argv)
    try: Replay(a.corpus,a.output,a.fixture_root,a.arm,a.hermes,a.provider_health,a.provider_config.read_text() if a.provider_config else "").run()
    except (ValueError,Blocked) as e: print(f"blocked: {e}",file=sys.stderr); return 2
    return 0
if __name__=="__main__": raise SystemExit(main())
