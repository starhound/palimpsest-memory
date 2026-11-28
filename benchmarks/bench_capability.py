#!/usr/bin/env python3
"""Palimpsest capability benchmark v2: isolated DBs per track, deterministic, no LLM, no network."""
import argparse, json, statistics, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from palimpsest.store import Store

def fresh(tmp, name):
    return Store(Path(tmp) / name)

def bench_recall(s):
    fixtures = [
        ("sample relay host at 192.0.2.52", "sample relay host address"),
        ("plex serves media from media.example.invalid", "where does plex serve from"),
        ("the relay droplet is 192.0.2.142", "relay droplet IP"),
        ("user prefers concise delta reports for ARR", "report style preference"),
        ("tunnel watchdog repairs every 10 minutes", "watchdog cadence"),
    ]
    for c, _ in fixtures:
        s.remember(c, "bench")
    passed = sum(1 for c, q in fixtures if s.search(q, limit=5) and s.search(q, limit=5)[0]["content"] == c)
    return {"track": "recall", "passed": passed, "total": len(fixtures), "score": round(passed / len(fixtures), 4)}

def bench_paraphrase(s):
    fixtures = [
        ("sample relay host at 192.0.2.52", "what is the jump host address"),
        ("user prefers concise delta reports", "how does the user like reports written"),
        ("tunnel watchdog repairs every 10 minutes", "how often does the watchdog fix things"),
    ]
    for c, _ in fixtures:
        s.remember(c, "bench")
    lex_ok = sum(1 for c, q in fixtures if any(r["content"] == c for r in s.search(q, limit=5, resolve=False)))
    hyb_ok = sum(1 for c, q in fixtures if any(r["content"] == c for r in s.search_hybrid(q, limit=5, resolve=False)))
    n = len(fixtures)
    return {"track": "paraphrase", "lexical": f"{lex_ok}/{n}", "hybrid": f"{hyb_ok}/{n}",
            "score": round(hyb_ok / n, 4), "lexical_score": round(lex_ok / n, 4)}

def bench_freshness(s):
    fixtures = [
        ("SSH tunnel port is 22222", "2026-08-01", "SSH tunnel port is 22333", "2026-09-15", "SSH tunnel port"),
        ("ARR creds live in /home/example/.config/agent/runtime.yaml", "2026-07-01",
         "ARR creds live in /etc/example/runtime.yaml", "2026-09-20", "ARR creds location"),
        ("media host is node-b at 192.0.2.176", "2026-06-01",
         "media host is node-a at 192.0.2.175", "2026-09-01", "plex host address"),
    ]
    for old, ot, new, nt, q in fixtures:
        s.remember(old, "bench", t_valid=ot)
        s.remember(new, "bench", t_valid=nt)
    passed = 0
    for old, ot, new, nt, q in fixtures:
        res = s.search(q, limit=5)
        if res and res[0]["content"] == new and res[0].get("freshness_applied"):
            passed += 1
    return {"track": "freshness", "passed": passed, "total": len(fixtures), "score": round(passed / len(fixtures), 4)}

def bench_bitemporal(s):
    s.remember("tunnel watchdog repairs every 10 minutes", "bench", t_valid="2026-08-01")
    s.remember("tunnel watchdog repairs every 15 minutes", "bench", t_valid="2026-09-10")
    past = s.search("watchdog", as_of="2026-09-01")
    now = s.search("watchdog")
    p_ok = bool(past) and past[0]["content"].endswith("10 minutes")
    n_ok = bool(now) and now[0]["content"].endswith("15 minutes")
    return {"track": "bi_temporal", "as_of_correct": p_ok, "current_correct": n_ok,
            "score": 1.0 if (p_ok and n_ok) else 0.0}

def bench_privacy(tmp):
    path = Path(tmp) / "priv.sqlite3"
    a = Store(path, workspace="tenant-a")
    b = Store(path, workspace="tenant-b")
    a.remember("tenant-a secret project codenamed Hound", "bench")
    b.remember("tenant-b secret project codenamed Fox", "bench")
    leaks = sum(1 for r in b.search("Hound", limit=10, resolve=False) if r["workspace"] == "tenant-a")
    leaks += sum(1 for r in a.search("Fox", limit=10, resolve=False) if r["workspace"] == "tenant-b")
    blocked = True
    try:
        b.forget(a.list_facts()[0]["id"])
        blocked = False
    except ValueError:
        pass
    return {"track": "privacy", "leaks": leaks, "cross_blocked": blocked,
            "score": 1.0 if (leaks == 0 and blocked) else 0.0}

def bench_latency(tmp):
    s = fresh(tmp, "lat.sqlite3")
    for i in range(50):
        s.remember(f"latency fact {i} about topic-{i % 7}", "bench")
    times = []
    for i in range(30):
        t0 = time.perf_counter()
        s.search(f"topic-{i % 7} fact", limit=5)
        times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    return {"track": "latency", "p50_ms": round(statistics.median(times), 2),
            "p95_ms": round(times[int(len(times) * 0.95) - 1], 2),
            "score": 1.0 if times[-1] < 100 else 0.5}

def bench_conflict_localization(tmp):
    from palimpsest.originals import localize_conflict
    cases = [
        ("SSH tunnel port is 22222", "SSH tunnel port is 22333", ["value"]),
        ("ARR creds live in /home/example/.config/agent/runtime.yaml",
         "ARR creds live in /etc/example/runtime.yaml", ["location"]),
        ("media host is node-a at 192.0.2.175", "media host is node-b at 192.0.2.176", None),
    ]
    passed = 0
    for a, b, expect in cases:
        r = localize_conflict(a, b)
        dis = sorted(d["role"] for d in r["disagreeing_roles"])
        if expect is None or set(expect).issubset(set(dis)):
            passed += 1
    n = len(cases)
    return {"track": "conflict_localization", "passed": passed, "total": n,
            "score": round(passed / n, 4)}

def bench_trust_backprop(tmp):
    s = fresh(tmp, "trust.sqlite3")
    f = s.remember("sample relay host at 192.0.2.52", "bench")
    s.provenance_repair(f["id"], user_confirmed=True)
    ep = s.decide("deploy via sample", "success", [f["id"]])
    s.outcome_feedback(ep["id"], positive=True, magnitude=0.3)
    t1 = s.fact_trust(f["id"])["trust"]
    s.outcome_feedback(ep["id"], positive=False, magnitude=0.5)
    t2 = s.fact_trust(f["id"])["trust"]
    hits = s.search("sample relay host")
    checks = [abs(t1 - 0.3) < 1e-6, t2 < t1, bool(hits) and "trust" in hits[0],
              hits[0]["trust"] == t2, s.health()["trust_backprop"] is True]
    passed = sum(1 for c in checks if c)
    return {"track": "trust_backprop", "passed": passed, "total": len(checks),
            "score": round(passed / len(checks), 4)}

def bench_canary(tmp):
    s = fresh(tmp, "can.sqlite3")
    s.plant_canary()
    s.remember("real fact about relays", "bench")
    checks = [
        s.search("canary") == [],                      # invisible in search
        all("canary" not in (f.get("content") or "") for f in s.list_facts()),  # invisible in export
        len(s.search("relays")) == 1,                  # real facts unaffected
        s.canary_alerts() == [],                       # no false tripwire
        s.health()["canaries_planted"] == 1,
        s.health()["canary_leaks"] == 0,
    ]
    # simulate foreign retrieval leak -> tripwire must fire
    import sqlite3
    cid = s.canaries()[0]["id"]
    db = sqlite3.connect(Path(tmp) / "can.sqlite3")
    db.execute("INSERT INTO retrieval_log(fact_id, workspace, query, at) VALUES(?, 'foreign-ws', 'q', 'now')", (cid,))
    db.commit(); db.close()
    checks.append(len(s.canary_alerts()) == 1)
    checks.append(s.health()["canary_leaks"] == 1)
    passed = sum(1 for c in checks if c)
    return {"track": "canary_tripwire", "passed": passed, "total": len(checks),
            "score": round(passed / len(checks), 4)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None)
    args = ap.parse_args()
    tmp = tempfile.mkdtemp()
    tracks = [
        bench_recall(fresh(tmp, "rec.sqlite3")),
        bench_paraphrase(fresh(tmp, "para.sqlite3")),
        bench_freshness(fresh(tmp, "fres.sqlite3")),
        bench_bitemporal(fresh(tmp, "bi.sqlite3")),
        bench_privacy(tmp),
        bench_latency(tmp),
        bench_conflict_localization(tmp),
        bench_trust_backprop(tmp),
        bench_canary(tmp),
    ]
    overall = round(sum(t["score"] for t in tracks) / len(tracks), 4)
    report = {"engine": "Palimpsest 0.3.0", "overall": overall, "tracks": tracks}
    print(json.dumps(report, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2))
        print("saved:", args.json)

if __name__ == "__main__":
    main()
