import json, os, subprocess, sys
import pytest
from amber.db import DB
from amber.engine import Engine
from amber import planner

ROOT = os.path.dirname(os.path.dirname(__file__))
SC = lambda n: os.path.join(ROOT, "amber", "data", f"scenario_{n}.json")
LATE = "Chase every submittal more than a week late, update the log as vendors reply, and tell me which ones put the schedule at risk"
SWG = "Get the 480 V switchgear package for Project Alpha ordered by 2027-03-15 within budget X"


@pytest.fixture
def eng(tmp_path):
    return Engine(DB(str(tmp_path / "t.db")))


def count(e, t="outbox"):
    return e.db.q1(f"SELECT COUNT(*) c FROM {t}")["c"]


def test_nothing_irreversible_before_approval(eng):
    r = eng.submit_job(LATE)
    assert r["status"] == "awaiting_approval" and count(eng) == 0 and len(r["pending_approvals"]) == 4


def test_boundary_exactly_seven_days_is_not_late(eng):
    r = eng.submit_job(LATE)
    assert "SUB-013" not in r["result"].get("escalation", {}) and all("SUB-013" not in p["description"] for p in r["pending_approvals"])


def test_rejected_email_is_not_sent_and_log_update_skipped(eng):
    r = eng.submit_job(LATE)
    first = r["pending_approvals"][0]
    eng.approve(first["approval_id"], False, "t", run=False)
    for p in eng.pending_approvals(r["job_id"]):
        eng.approve(p["approval_id"], True, "t", run=False)
    eng.run_job(r["job_id"])
    assert count(eng) == 3
    mark = eng.db.q1("SELECT status FROM steps WHERE name='mark_SUB-011_r1'")
    assert mark["status"] == "skipped"


def test_rerun_never_duplicates(eng):
    r = eng.submit_job(LATE)
    eng.approve_all(r["job_id"], "t")
    for _ in range(5):
        eng.run_job(r["job_id"])
    assert count(eng) == 4


def test_outage_is_retried_without_a_human(eng):
    eng.db.kv_set("fail:send_email", 2)
    r = eng.submit_job(LATE)
    eng.approve_all(r["job_id"], "t")
    assert count(eng) == 4
    assert any(a["status"] == "failed_attempt" for a in eng.action_log(r["job_id"]))


def test_persistent_outage_asks_a_human_then_recovers(eng):
    eng.db.kv_set("fail:send_email", 100)
    r = eng.submit_job(LATE)
    eng.approve_all(r["job_id"], "t")
    for _ in range(3):
        eng.tick(1)
    e = eng.envelope(r["job_id"])
    assert e["status"] == "needs_human" and count(eng) == 0
    eng.db.kv_set("fail:send_email", 0)
    e = eng.resolve_step(r["job_id"], next(s["name"] for s in eng.steps(r["job_id"]) if s["status"] == "needs_human"), "retry")
    eng.approve_all(r["job_id"], "t")
    assert count(eng) >= 1


def test_full_late_submittal_scenario(eng):
    r = eng.submit_job(LATE, scenario=SC("late_submittals"))
    jid = r["job_id"]
    eng.approve_all(jid, "t")
    for _ in range(10):
        eng.tick(1)
        if eng.pending_approvals(jid):
            eng.approve_all(jid, "t")
    r = eng.envelope(jid)
    assert r["status"] == "done"
    assert r["result"]["at_risk"] == ["SUB-014"]
    assert any("SUB-017" in x for x in r["reasons"]) and any("SUB-012" in x for x in r["reasons"])
    assert r["needs_human"] and r["sources"] and 0 < r["confidence"] <= 0.9
    dup = eng.db.q1("SELECT COUNT(*) c FROM (SELECT to_addr,subject FROM outbox GROUP BY to_addr,subject HAVING COUNT(*)>1)")["c"]
    assert dup == 0 and count(eng) == 5  # 4 first-round + 1 second-round to the silent vendor
    assert eng.db.q1("SELECT status FROM submittals WHERE number='SUB-011'")["status"] == "submitted"


def test_conductor_catches_specialist_disagreement(eng):
    r = eng.submit_job(SWG)
    p = r["pending_approvals"][0]
    assert "V-A" in p["description"] and "V-B" in p["payload"]["rationale"] and "non-compliant" in p["payload"]["rationale"]
    r = eng.approve_all(r["job_id"], "t")
    assert r["result"]["vendor_id"] == "V-A" and r["result"]["deadline_met"] is True and count(eng, "orders") == 1
    assert any("V-D" in f for f in r["result"]["follow_ups"])


def test_price_change_supersedes_approval_and_switches_vendor(eng):
    r = eng.submit_job(SWG, scenario=SC("switchgear"))
    old = r["pending_approvals"][0]["approval_id"]
    eng.tick(2)
    r = eng.envelope(r["job_id"])
    assert eng.db.q1("SELECT status FROM approvals WHERE id=?", (old,))["status"] == "superseded"
    assert "V-C" in r["pending_approvals"][0]["description"]
    assert count(eng, "orders") == 0


def test_stale_approval_cannot_authorise_changed_arguments(eng):
    r = eng.submit_job(SWG)
    ap = r["pending_approvals"][0]
    # the order's arguments change after the human was shown them (here: amount edited in the stored plan)
    args = json.loads(eng.db.q1("SELECT args FROM steps WHERE name='order'")["args"]); args["amount"] = 999999.0
    eng.db.x("UPDATE steps SET args=? WHERE name='order'", (json.dumps(args),))
    eng.approve(ap["approval_id"], True, "t")
    assert count(eng, "orders") == 0, "an approval is bound to the exact arguments it was given for"
    assert eng.db.q1("SELECT status FROM approvals WHERE id=?", (ap["approval_id"],))["status"] == "superseded"


def test_order_after_price_change_cannot_be_undone_only_alerts(eng):
    r = eng.submit_job(SWG)
    eng.approve_all(r["job_id"], "t")
    eng.replan(r["job_id"], "bids", "price changed")
    assert count(eng, "orders") == 1 and eng.envelope(r["job_id"])["alerts"]


def test_faulty_specialist_output_is_rejected_and_retried(eng):
    eng.db.kv_set("faulty:spec_checker", 2)
    r = eng.submit_job(SWG)
    assert r["status"] == "awaiting_approval"
    assert any(a["status"] == "failed_attempt" and "schema validation" in json.dumps(a["output"]) for a in eng.action_log(r["job_id"]))


def test_infeasible_package_escalates_instead_of_guessing(eng):
    eng.db.x("UPDATE budgets SET amount=100000")
    r = eng.submit_job(SWG)
    assert r["status"] == "needs_human" and not r["pending_approvals"] and count(eng, "orders") == 0
    r = eng.resolve_step(r["job_id"], "reconcile", "V-C")
    assert r["pending_approvals"] and "V-C" in r["pending_approvals"][0]["description"]  # a person's choice still needs the order approval


def test_unknown_job_escalates(eng):
    r = eng.submit_job("Reconcile concrete pour tickets against the Level 3 deck invoice")
    assert r["status"] == "done" or r["needs_human"]
    assert r["needs_human"] and "not recognised" in " ".join(r["reasons"]) and r["confidence"] == 0.0


def test_llm_planner_rejects_hallucinated_tool_and_accepts_valid_plan(eng):
    bad = lambda p: json.dumps({"can_complete": True, "steps": [{"name": "a", "tool": "order_concrete", "args": {}}]})
    assert planner.plan("pour tickets vs invoice", bad)["kind"] == "unknown"
    good = lambda p: json.dumps({"can_complete": True, "steps": [{"name": "late", "tool": "list_late_submittals", "args": {"threshold_days": 20}}]})
    r = eng.submit_job("something novel about old submittals", llm=good)
    assert r["status"] == "done" and r["plan"]["planner"] == "llm" and r["sources"]


def test_llm_plan_cannot_bypass_approval(eng):
    plan = lambda p: json.dumps({"can_complete": True, "steps": [{"name": "mail", "tool": "send_email", "args": {"to": "a@example.test", "subject": "s", "body": "b"}}]})
    r = eng.submit_job("email somebody something novel", llm=plan)
    assert r["status"] == "awaiting_approval" and count(eng) == 0


def test_duplicate_job_is_refused(eng):
    a = eng.submit_job(LATE); b = eng.submit_job(LATE)
    assert a["job_id"] == b["job_id"] and b["alerts"]


def test_kill_midway_and_restart_does_not_resend(tmp_path):
    path = str(tmp_path / "k.db")
    e = Engine(DB(path))
    r = e.submit_job(LATE)
    for p in e.pending_approvals(r["job_id"]):
        e.approve(p["approval_id"], True, "t", run=False)
    cmd = [sys.executable, "-m", "amber.cli", "run", "--db", path, "--job", r["job_id"]]
    rc = subprocess.run(cmd, env=dict(os.environ, AMBER_CRASH_AFTER_EFFECTS="2"), cwd=ROOT).returncode
    assert rc == 137 and count(Engine(DB(path))) == 2
    subprocess.run(cmd, cwd=ROOT, check=True)
    e2 = Engine(DB(path))
    assert count(e2) == 4
    assert any(a["kind"] == "recovery" for a in e2.action_log(r["job_id"]))


def test_every_answer_has_sources_and_confidence(eng):
    for goal in (LATE, SWG, "Which activities are at risk on schedule float?"):
        r = eng.submit_job(goal)
        assert isinstance(r["sources"], list) and r["sources"] and 0 <= r["confidence"] <= 1 and isinstance(r["needs_human"], bool)


def test_mcp_server_speaks_the_protocol(tmp_path):
    import asyncio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "amber.mcp_server"], cwd=ROOT, env=dict(os.environ, AMBER_DB=str(tmp_path / "m.db")))
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = {t.name for t in (await s.list_tools()).tools}
                assert {"submit_job", "approve_action", "get_job_status", "advance_time", "get_action_log"} <= names
                out = await s.call_tool("submit_job", {"goal": "Which activities are at risk on schedule float?"})
                data = json.loads(out.content[0].text)
                assert data["status"] == "done" and data["sources"] and "confidence" in data
    asyncio.run(go())
