"""python -m amber.cli {demo,run,serve,bench,log} ..."""
import argparse, json, os, subprocess, sys, tempfile, time
HERE = os.path.dirname(__file__)
SC = lambda n: os.path.join(HERE, "data", f"scenario_{n}.json")
LATE = "Chase every submittal more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk"
SWG = "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X"


def say(t=""):
    print(t, flush=True)


def engine(path):
    from .engine import Engine
    from .db import DB
    return Engine(DB(path))


def fresh(path):
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(path + ext):
            os.remove(path + ext)
    return engine(path)


def demo_late(path):
    e = fresh(path)
    say("DAY 0 - job: " + LATE)
    r = e.submit_job(LATE, scenario=SC("late_submittals"))
    jid = r["job_id"]
    say(f"  plan by {r['plan']['planner']}: {r['plan']['why']}")
    say(f"  status={r['status']}; {len(r['pending_approvals'])} emails wait for a person (irreversible):")
    for p in r["pending_approvals"]:
        say("   - " + p["description"])
    say("  human approves all (logged as 'demo-human'). First send hits a simulated outage and is retried on its own.")
    r = e.approve_all(jid, "demo-human")
    for d in range(1, 9):
        e.tick(1)
        r = e.envelope(jid)
        if r["pending_approvals"]:
            say(f"DAY {d} - silent vendors after 3 days: Amber escalates to a 2nd chase, waiting for approval:")
            for p in r["pending_approvals"]:
                say("   - " + p["description"])
            r = e.approve_all(jid, "demo-human")
        elif r["status"] != "done":
            say(f"DAY {d} - status={r['status']}; replies so far: {[(x['number'], x['class']) for x in r['result'].get('replies_so_far', [])]}")
        else:
            say(f"DAY {d} - all replies in or rounds exhausted: job complete")
        if r["status"] == "done":
            break
    say("\nFINAL REPORT"); say("  " + r["result"]["summary"])
    for row in r["result"]["schedule_risk"]:
        say(f"   {row['submittal']} {row['activity']:<36} float {row['float_days']:>4} d  {row['rating']:<8} (basis: {row['basis']})")
    say("  needs a person:"); [say("   - " + x) for x in r["reasons"]]
    say(f"  confidence={r['confidence']}  needs_human={r['needs_human']}  sources={len(r['sources'])}")
    n = e.db.q1("SELECT COUNT(*) c FROM outbox")["c"]; dup = e.db.q1("SELECT COUNT(*) c FROM (SELECT to_addr,subject FROM outbox GROUP BY to_addr,subject HAVING COUNT(*)>1)")["c"]
    say(f"  emails actually sent: {n}; duplicate emails: {dup}; actions logged: {len(e.action_log(jid))}")
    return e, jid


def demo_switchgear(path):
    e = fresh(path)
    say("DAY 0 - job: " + SWG)
    r = e.submit_job(SWG, scenario=SC("switchgear"))
    jid = r["job_id"]
    say(f"  plan: {r['plan']['why']}")
    p = r["pending_approvals"][0]
    say(f"  needs approval: {p['description']}\n  why: {p['payload']['rationale']}")
    e.tick(1); e.tick(1)
    r = e.envelope(jid)
    say("DAY 2 - Vendor A re-quotes its price above budget. Amber supersedes the old approval, re-runs the analysis:")
    say("  " + [a for a in e.action_log(jid) if a["name"] == "replan"][-1]["output"]["reason"])
    p = r["pending_approvals"][0]
    say(f"  new approval: {p['description']}\n  why: {p['payload']['rationale']}")
    r = e.approve_all(jid, "demo-human")
    say("\nFINAL: " + r["result"]["summary"])
    for d in r["result"]["disagreements"]:
        say(f"  disagreement caught ({' vs '.join(d['between'])}): {d['detail']}")
    for f in r["result"]["follow_ups"]:
        say("  follow-up: " + f)
    say(f"  deadline met: {r['result']['deadline_met']}; confidence={r['confidence']}; orders placed: {e.db.q1('SELECT COUNT(*) c FROM orders')['c']}")
    return e, jid


def demo_restart(path):
    e = fresh(path)
    r = e.submit_job(LATE, scenario=SC("late_submittals"))
    jid = r["job_id"]
    for p in e.pending_approvals(jid):
        e.approve(p["approval_id"], True, "demo-human", run=False)
    say("Approved 4 emails. Now running the job in a separate process that will be killed after the 2nd email is sent...")
    env = dict(os.environ, AMBER_CRASH_AFTER_EFFECTS="2")
    rc = subprocess.run([sys.executable, "-m", "amber.cli", "run", "--db", path, "--job", jid], env=env, cwd=os.path.dirname(HERE)).returncode
    e = engine(path)
    say(f"  process died (exit code {rc}). Emails in outbox: {e.db.q1('SELECT COUNT(*) c FROM outbox')['c']}. Steps still 'running': {[s['name'] for s in e.steps(jid) if s['status']=='running']}")
    say("Restarting a brand-new process; it reloads state from the database and resumes...")
    subprocess.run([sys.executable, "-m", "amber.cli", "run", "--db", path, "--job", jid], cwd=os.path.dirname(HERE), check=True)
    e = engine(path)
    n = e.db.q1("SELECT COUNT(*) c FROM outbox")["c"]
    dup = e.db.q1("SELECT COUNT(*) c FROM (SELECT to_addr,subject FROM outbox GROUP BY to_addr,subject HAVING COUNT(*)>1)")["c"]
    say(f"  emails in outbox after recovery: {n} (expected 4); duplicates: {dup}")
    for a in e.action_log(jid):
        if a["kind"] == "recovery" or a["status"] == "idempotent_skip" or (a["name"] == "send_email" and (a["output"] or {}).get("deduplicated")):
            say(f"  log: {a['kind']}/{a['name']} step={a['step']} status={a['status']}")
    return e, jid


def demo_unknown(path):
    e = fresh(path)
    goal = "Reconcile the concrete pour tickets against the Level 3 deck invoice"
    r = e.submit_job(goal)
    say(f"job: {goal}\n  status={r['status']} needs_human={r['needs_human']} confidence={r['confidence']}")
    for x in r["reasons"]:
        say("  " + x)
    say("  (with ANTHROPIC_API_KEY set, the LLM planner may compose a validated plan from the tool catalog instead)")


def bench(path):
    rows = []
    for name, fn in (("late_submittals", demo_late), ("switchgear", demo_switchgear)):
        so = sys.stdout; sys.stdout = open(os.devnull, "w")
        t = time.time()
        try:
            e, jid = fn(path)
        finally:
            sys.stdout = so
        rows.append((name, round(time.time() - t, 2), len(e.action_log(jid))))
    say("job              wall_seconds  actions_logged  llm_tokens  cost_usd")
    for n, s, a in rows:
        say(f"{n:<16} {s:>10}  {a:>14}  {0:>10}  {0:>8}")


def main():
    ap = argparse.ArgumentParser(prog="amber")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo"); d.add_argument("which", choices=["late-submittals", "switchgear", "restart", "unknown"]); d.add_argument("--db", default="demo_state.db")
    r = sub.add_parser("run"); r.add_argument("--db", required=True); r.add_argument("--job", required=True)
    b = sub.add_parser("bench"); b.add_argument("--db", default="bench_state.db")
    l = sub.add_parser("log"); l.add_argument("--db", required=True); l.add_argument("--job")
    sub.add_parser("serve")
    a = ap.parse_args()
    if a.cmd == "demo":
        {"late-submittals": demo_late, "switchgear": demo_switchgear, "restart": demo_restart, "unknown": demo_unknown}[a.which](a.db)
    elif a.cmd == "run":
        e = engine(a.db); e.run_job(a.job); say(json.dumps({"job": a.job, "status": e.envelope(a.job)["status"]}))
    elif a.cmd == "bench":
        bench(a.db)
    elif a.cmd == "log":
        for x in engine(a.db).action_log(a.job):
            say(json.dumps(x))
    elif a.cmd == "serve":
        from .mcp_server import mcp
        mcp.run()


if __name__ == "__main__":
    main()
