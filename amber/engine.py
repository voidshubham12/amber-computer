"""Amber's execution engine: durable plan, approval gate, idempotency, retries, replanning, restart recovery."""
import hashlib, json, os, uuid
from . import jobs, planner, specialists, world
from .db import DB, DependencySkipped, ToolError, day_to_date, date_to_day, DB as _DB

MAX_ATTEMPTS = 3        # tries per run before backing off to the next tick
MAX_TOTAL = 6           # tries in total before a person is asked
TERMINAL = ("done", "cancelled")
_effects = 0


def maybe_crash():
    """Test hook: die abruptly after N irreversible side effects, before the step is recorded as done."""
    global _effects
    n = os.environ.get("AMBER_CRASH_AFTER_EFFECTS")
    if n:
        _effects += 1
        if _effects >= int(n):
            os._exit(137)


def resolve(v, results):
    if isinstance(v, str) and v.startswith("$"):
        name, *path = v[1:].split(".")
        if name not in results:
            raise DependencySkipped(name)
        cur = results[name]
        for p in path:
            cur = cur[int(p)] if isinstance(cur, list) else cur[p]
        return cur
    if isinstance(v, dict):
        return {k: resolve(x, results) for k, x in v.items()}
    if isinstance(v, list):
        return [resolve(x, results) for x in v]
    return v


def _hash(args):
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Ctx:
    def __init__(self, engine, job, step, results):
        self.engine, self.db, self.job, self.step, self.results = engine, engine.db, job, step, results
        self.day, self.today = engine.db.sim_day(), engine.db.today()
        self.override = engine.db.kv_get(f"override:{job['id']}:{step}")

    def call_tool(self, name, args):
        assert world.TOOLS[name]["risk"] != "irreversible", "handlers may not take irreversible actions"
        out = world.call_tool(self.db, name, args)
        self.db.log("tool", name, self.job["id"], self.step, args, out["data"])
        return out


class Engine:
    def __init__(self, db=None):
        self.db = db or DB()
        world.seed(self.db)

    # ---------- submitting and loading ----------
    def submit_job(self, goal, params=None, scenario=None, llm=None):
        dup = self.db.q1("SELECT id FROM jobs WHERE goal=? AND status NOT IN ('done','cancelled')", (goal,))
        if dup:
            self.db.log("decision", "duplicate_job_refused", dup["id"], output={"goal": goal})
            e = self.envelope(dup["id"]); e["alerts"] = e["alerts"] + ["identical job already active: returning it instead of starting a second"]
            return e
        p = planner.plan(goal, llm)
        if params:
            p["params"].update(params)
        jid = "job-" + uuid.uuid4().hex[:8]
        with self.db.tx():
            self.db.x("INSERT INTO jobs(id,goal,kind,params,plan_meta,status,created_day,updated_day) VALUES(?,?,?,?,?,?,?,?)",
                      (jid, goal, p["kind"], json.dumps(p["params"]), json.dumps({k: p[k] for k in ("planner", "confidence", "why")}), "planned", self.db.sim_day(), self.db.sim_day()))
            self.add_steps(jid, jobs.build_plan(p["kind"], p["params"], jid))
            self.db.log("decision", "plan_created", jid, output={"kind": p["kind"], "params": p["params"], "planner": p["planner"], "why": p["why"], "confidence": p["confidence"]})
        if scenario:
            self.load_scenario(scenario)
            self._apply_events(self.db.sim_day())
        self.run_job(jid)
        return self.envelope(jid)

    def add_steps(self, jid, steps, after=None):
        """Insert steps (idempotent by name). `after` is a step name; omitted means append."""
        steps = [s for s in steps if not self.db.q1("SELECT 1 FROM steps WHERE job_id=? AND name=?", (jid, s["name"]))]
        if not steps:
            return
        if after is None:
            base = (self.db.q1("SELECT COALESCE(MAX(ord),0) m FROM steps WHERE job_id=?", (jid,))["m"])
        else:
            base = self.db.q1("SELECT ord FROM steps WHERE job_id=? AND name=?", (jid, after))["ord"]
            self.db.x("UPDATE steps SET ord=ord+? WHERE job_id=? AND ord>?", (len(steps), jid, base))
        for i, s in enumerate(steps, 1):
            self.db.x("INSERT INTO steps(job_id,name,ord,kind,ref,args,risk,status,parent) VALUES(?,?,?,?,?,?,?,?,?)",
                      (jid, s["name"], base + i, s["kind"], s["ref"], json.dumps(s["args"]), s["risk"], "pending", s.get("parent")))

    def steps(self, jid):
        return self.db.q("SELECT * FROM steps WHERE job_id=? ORDER BY ord", (jid,))

    def _results(self, jid):
        return {r["name"]: json.loads(r["result"]) for r in self.db.q("SELECT name,result FROM steps WHERE job_id=? AND status='done'", (jid,))}

    def _set(self, jid, name, status, **kw):
        sets, vals = ["status=?"], [status]
        for k, v in kw.items():
            sets.append(f"{k}=?"); vals.append(v)
        self.db.x(f"UPDATE steps SET {','.join(sets)} WHERE job_id=? AND name=?", (*vals, jid, name))

    # ---------- the run loop ----------
    def run_job(self, jid):
        job = self.db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
        if job["status"] in TERMINAL:
            return
        for st in self.db.q("SELECT name FROM steps WHERE job_id=? AND status='running'", (jid,)):
            self._set(jid, st["name"], "pending")  # a step left 'running' means we died mid-step
            self.db.log("recovery", "resume_after_restart", jid, st["name"], output={"note": "step was running when the process stopped; re-running it (side effects are idempotent)"})
        blocked = None
        while True:
            nxt = next((s for s in self.steps(jid) if s["status"] not in ("done", "skipped")), None)
            if nxt is None:
                break
            if nxt["status"] in ("needs_human", "failed") and nxt["attempts"] >= MAX_TOTAL and not self.db.kv_get(f"override:{jid}:{nxt['name']}"):
                self._set(jid, nxt["name"], "needs_human")
                blocked = "needs_human"; break
            if nxt["status"] == "needs_human":
                if self.db.kv_get(f"override:{jid}:{nxt['name']}"):
                    self._set(jid, nxt["name"], "pending", attempts=0)
                    self.db.log("decision", "human_resolution_applied", jid, nxt["name"], output={"choice": self.db.kv_get(f"override:{jid}:{nxt['name']}")})
                    continue
                blocked = "needs_human"; break
            outcome = self._exec(job, nxt, self._results(jid))
            if outcome in ("done", "skipped"):
                continue
            blocked = outcome; break
        status = {None: "done", "approval": "awaiting_approval", "waiting": "waiting", "needs_human": "needs_human", "failed": "retrying"}[blocked]
        if status == "done":
            fin = self.db.q1("SELECT result FROM steps WHERE job_id=? AND name IN ('final_report','triage') AND status='done'", (jid,))
            self.db.x("UPDATE jobs SET report=? WHERE id=?", (fin["result"] if fin else None, jid))
        self.db.x("UPDATE jobs SET status=?, updated_day=? WHERE id=?", (status, self.db.sim_day(), jid))

    def _exec(self, job, st, results):
        db, jid, name = self.db, job["id"], st["name"]
        try:
            args = resolve(json.loads(st["args"]), results)
            for need in args.pop("_needs", []):
                if need not in results:
                    raise DependencySkipped(need)
        except DependencySkipped as e:
            self._set(jid, name, "skipped", error=f"dependency '{e}' was skipped or not done")
            db.log("decision", "step_skipped", jid, name, output={"reason": f"dependency {e} skipped"})
            return "skipped"
        why = args.pop("_why", None)
        # ---- approval gate: nothing irreversible runs without a human yes bound to these exact arguments ----
        if st["risk"] == "irreversible":
            ap = self._latest_approval(jid, name)
            h = _hash(args)
            if ap is None or ap["args_hash"] != h:
                self._request_approval(job, st, args, why, h, ap)
                self._lookahead_approvals(job, st, results)
                self._set(jid, name, "pending_approval")
                return "approval"
            if ap["status"] == "pending":
                self._set(jid, name, "pending_approval")
                return "approval"
            if ap["status"] == "rejected":
                self._set(jid, name, "skipped", error="rejected by human")
                db.log("decision", "step_skipped", jid, name, output={"reason": "human rejected", "by": ap["decided_by"]})
                return "skipped"
        # ---- idempotency: a logical action already done is never done again ----
        idem = args.get("idem_key")
        if idem:
            prior = db.q1("SELECT result FROM idem WHERE key=?", (idem,))
            if prior:
                with db.tx():
                    self._set(jid, name, "done", result=prior["result"])
                    db.log(st["kind"], st["ref"], jid, name, args, json.loads(prior["result"])["data"], "idempotent_skip", idem)
                return "done"
        self._set(jid, name, "running")
        out = None
        for _ in range(MAX_ATTEMPTS):
            try:
                out = self._invoke(job, st, args, results)
                break
            except ToolError as e:
                db.x("UPDATE steps SET attempts=attempts+1, error=? WHERE job_id=? AND name=?", (str(e), jid, name))
                db.log(st["kind"], st["ref"], jid, name, args, {"error": str(e)}, "failed_attempt", idem)
        if out is None:
            n = db.q1("SELECT attempts FROM steps WHERE job_id=? AND name=?", (jid, name))["attempts"]
            self._set(jid, name, "needs_human" if n >= MAX_TOTAL else "failed")
            return "needs_human" if n >= MAX_TOTAL else "failed"
        if st["risk"] == "irreversible":
            maybe_crash()
        if out["outcome"] == "waiting":
            if st["status"] != "waiting":
                db.log("func", st["ref"], jid, name, {k: v for k, v in args.items() if k != "items"}, {"waiting": out.get("reason")}, "waiting")
            self._set(jid, name, "waiting")
            return "waiting"
        record = json.dumps({k: out.get(k) for k in ("data", "sources", "confidence", "specialist", "needs_human") if k in out}, default=str)
        if out["outcome"] == "needs_human":
            with db.tx():
                self._set(jid, name, "needs_human", result=record, error=out.get("reason"))
                db.log("decision", "needs_human", jid, name, {"reason": out.get("reason")}, out["data"], "needs_human")
            return "needs_human"
        with db.tx():
            if out.get("new_steps"):
                self.add_steps(jid, out["new_steps"], after=name)
                db.log("decision", "plan_extended", jid, name, output={"added": [s["name"] for s in out["new_steps"]]})
            self._set(jid, name, "done", result=record, error=None)
            if idem:
                db.x("INSERT OR IGNORE INTO idem(key,result,sim_day) VALUES(?,?,?)", (idem, record, db.sim_day()))
            kind = {"tool": "tool", "specialist": "specialist"}.get(st["kind"], "func")
            db.log(kind, st["ref"], jid, name, args if st["kind"] != "func" else {"args": list(args)}, out["data"] if st["kind"] != "func" else {"confidence": out.get("confidence")}, "ok", idem)
        return "done"

    def _invoke(self, job, st, args, results):
        if st["kind"] == "tool":
            return {"outcome": "done", **world.call_tool(self.db, st["ref"], args)}
        if st["kind"] == "specialist":
            return {"outcome": "done", **specialists.call(self.db, st["ref"], args)}
        return jobs.HANDLERS[st["ref"]](Ctx(self, job, st["name"], results), args)

    # ---------- approvals ----------
    def _latest_approval(self, jid, step):
        return self.db.q1("SELECT * FROM approvals WHERE job_id=? AND step=? AND status!='superseded' ORDER BY id DESC LIMIT 1", (jid, step))

    def _request_approval(self, job, st, args, why, h, old):
        with self.db.tx():
            if old:
                self.db.x("UPDATE approvals SET status='superseded' WHERE id=?", (old["id"],))
                self.db.log("approval", "superseded", job["id"], st["name"], {"approval_id": old["id"]}, {"reason": "arguments changed since it was requested"})
            desc = (f"Send email to {args['to']}: {args['subject']}" if st["ref"] == "send_email" else
                    f"Place order with {args.get('vendor_id')} for {args.get('amount')}" if st["ref"] == "place_order" else f"{st['ref']} {args}")
            cur = self.db.x("INSERT INTO approvals(job_id,step,tool,description,payload,args_hash,status,created_day) VALUES(?,?,?,?,?,?,?,?)",
                            (job["id"], st["name"], st["ref"], desc, json.dumps({"args": args, "rationale": why}, default=str), h, "pending", self.db.sim_day()))
            self.db.log("approval", "requested", job["id"], st["name"], {"approval_id": cur.lastrowid, "description": desc}, {"rationale": why})

    def _lookahead_approvals(self, job, st, results):
        """Ask for every approval that is already decidable in one go, so a person approves a batch, not one email at a time."""
        for s in self.steps(job["id"]):
            if s["ord"] <= st["ord"] or s["risk"] != "irreversible" or s["status"] not in ("pending", "pending_approval"):
                continue
            try:
                a = resolve(json.loads(s["args"]), results)
                a.pop("_needs", None); why = a.pop("_why", None)
            except (DependencySkipped, KeyError):
                continue
            ap = self._latest_approval(job["id"], s["name"])
            if ap is None or ap["args_hash"] != _hash(a):
                self._request_approval(job, s, a, why, _hash(a), ap)
                self._set(job["id"], s["name"], "pending_approval")

    def pending_approvals(self, jid=None):
        rows = self.db.q("SELECT * FROM approvals WHERE status='pending' AND (? IS NULL OR job_id=?) ORDER BY id", (jid, jid))
        return [{"approval_id": r["id"], "job_id": r["job_id"], "step": r["step"], "action": r["tool"], "description": r["description"], "payload": json.loads(r["payload"]), "irreversible": True} for r in rows]

    def approve(self, approval_id, approve=True, by="human", note="", run=True):
        ap = self.db.q1("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if ap is None or ap["status"] != "pending":
            raise ValueError(f"approval {approval_id} is not pending")
        self.db.x("UPDATE approvals SET status=?, decided_by=?, note=?, decided_day=? WHERE id=?", ("approved" if approve else "rejected", by, note, self.db.sim_day(), approval_id))
        self.db.log("approval", "approved" if approve else "rejected", ap["job_id"], ap["step"], {"approval_id": approval_id, "by": by}, {"note": note})
        if run:
            self.run_job(ap["job_id"])
        return self.envelope(ap["job_id"])

    def approve_all(self, jid, by="human"):
        for p in self.pending_approvals(jid):
            self.approve(p["approval_id"], True, by, run=False)
        self.run_job(jid)
        return self.envelope(jid)

    def resolve_step(self, jid, step, choice="retry", by="human"):
        self.db.kv_set(f"override:{jid}:{step}", choice)
        self.db.log("decision", "human_choice_recorded", jid, step, {"choice": choice, "by": by})
        self.run_job(jid)
        return self.envelope(jid)

    def cancel_job(self, jid, by="human"):
        self.db.x("UPDATE jobs SET status='cancelled' WHERE id=?", (jid,))
        self.db.log("decision", "job_cancelled", jid, output={"by": by})
        return self.envelope(jid)

    # ---------- time and events ----------
    def load_scenario(self, path):
        name = os.path.basename(path)
        if self.db.kv_get(f"scenario:{name}"):
            return
        with self.db.tx():
            for e in json.load(open(path)):
                self.db.x("INSERT INTO events(day,type,payload) VALUES(?,?,?)", (e["day"], e["type"], json.dumps(e)))
            self.db.kv_set(f"scenario:{name}", True)

    def tick(self, days=1):
        for _ in range(days):
            d = self.db.sim_day() + 1
            self.db.kv_set("sim_day", d)
            self.db.log("clock", "advance", output={"sim_day": d, "date": day_to_date(d).isoformat()})
            self._apply_events(d)
            for j in self.db.q("SELECT id FROM jobs WHERE status NOT IN ('done','cancelled')"):
                self.run_job(j["id"])

    def _apply_events(self, upto):
        for ev in self.db.q("SELECT * FROM events WHERE applied=0 AND day<=? ORDER BY day,id", (upto,)):
            e = json.loads(ev["payload"])
            with self.db.tx():
                t = e["type"]
                if t == "vendor_reply":
                    self.db.x("INSERT INTO inbox(from_addr,related,body,sim_day) VALUES(?,?,?,?)", (e["from"], e["submittal"], e["body"], self.db.sim_day()))
                elif t == "tool_outage":
                    self.db.kv_set(f"fail:{e['tool']}", self.db.kv_get(f"fail:{e['tool']}", 0) + e["count"])
                elif t == "schedule_slip":
                    a = self.db.q1("SELECT needed_by FROM activities WHERE id=?", (e["activity"],))
                    self.db.x("UPDATE activities SET needed_by=? WHERE id=?", (day_to_date(date_to_day(a["needed_by"]) + e["days"]).isoformat(), e["activity"]))
                elif t == "price_change":
                    old = world.update_bid_price(self.db, e["vendor_id"], e["item"], e["price"])
                    e["old_price"] = old
                self.db.x("UPDATE events SET applied=1 WHERE id=?", (ev["id"],))
                self.db.log("event", t, output=e)
            if e["type"] == "price_change":
                for j in self.db.q("SELECT id FROM jobs WHERE kind='procure_package' AND status NOT IN ('done','cancelled')"):
                    self.replan(j["id"], "bids", f"{e['vendor_id']} price changed {e.get('old_price')} -> {e['price']}")

    def replan(self, jid, from_step, reason):
        order = self.db.q1("SELECT status FROM steps WHERE job_id=? AND name='order'", (jid,))
        if order and order["status"] == "done":
            self._alert(jid, f"{reason}, but the order was already placed; it cannot be undone. A person should talk to the vendor.")
            return
        with self.db.tx():
            o = self.db.q1("SELECT ord FROM steps WHERE job_id=? AND name=?", (jid, from_step))["ord"]
            self.db.x("DELETE FROM steps WHERE job_id=? AND ord>? AND parent IS NOT NULL", (jid, o))
            self.db.x("UPDATE steps SET status='pending', result=NULL, attempts=0, error=NULL WHERE job_id=? AND ord>=?", (jid, o))
            self.db.x("UPDATE approvals SET status='superseded' WHERE job_id=? AND status IN ('pending','approved')", (jid,))
            self.db.x("DELETE FROM kv WHERE k LIKE ?", (f"override:{jid}:%",))
            self.db.x("UPDATE jobs SET status='replanning' WHERE id=?", (jid,))
            self.db.log("decision", "replan", jid, from_step, output={"reason": reason, "note": "pending approvals superseded; analysis re-run on current data"})

    def _alert(self, jid, text):
        a = json.loads(self.db.q1("SELECT alerts FROM jobs WHERE id=?", (jid,))["alerts"]); a.append(text)
        self.db.x("UPDATE jobs SET alerts=? WHERE id=?", (json.dumps(a), jid))
        self.db.log("decision", "alert", jid, output={"alert": text})

    # ---------- reporting ----------
    def envelope(self, jid):
        job = self.db.q1("SELECT * FROM jobs WHERE id=?", (jid,))
        steps = self.steps(jid)
        report = json.loads(job["report"]) if job["report"] else None
        pend = self.pending_approvals(jid)
        reasons = [f"approval needed: {p['description']}" for p in pend]
        reasons += [f"step '{s['name']}': {s['error']}" for s in steps if s["status"] in ("needs_human", "failed") and s["error"]]
        if report:
            reasons += [f"{i['number']}: {i['reason']}" for i in report["data"].get("needs_human_items", [])]
        if report:
            result, srcs, conf = report["data"], report["sources"], report["confidence"]
        else:
            done = self._results(jid)
            confs = [v["confidence"] for v in done.values() if v.get("confidence") is not None]
            srcs = [s for v in done.values() for s in v.get("sources", [])]
            conf = round(min(confs), 2) if confs else 0.0
            result = {"in_progress": True, "replies_so_far": self.db.kv_get(f"replies:{jid}", [])}
            blocked = next((s for s in steps if s["status"] == "needs_human" and s["result"]), None)
            if blocked:
                result["escalation"] = json.loads(blocked["result"])["data"]
        seen, uniq = set(), []
        for s in srcs:
            k = (s["document"], s["locator"])
            if k not in seen:
                seen.add(k); uniq.append(s)
        needs = job["status"] in ("awaiting_approval", "needs_human") or bool(reasons) or (report is not None and conf < jobs.CONF_THRESHOLD)
        return {"job_id": jid, "goal": job["goal"], "kind": job["kind"], "status": job["status"], "sim_day": self.db.sim_day(), "sim_date": self.db.today().isoformat(),
                "result": result, "sources": uniq[:60], "confidence": conf, "needs_human": needs, "reasons": reasons,
                "pending_approvals": pend, "alerts": json.loads(job["alerts"]), "plan": json.loads(job["plan_meta"]),
                "steps": [{"name": s["name"], "status": s["status"]} for s in steps]}

    def action_log(self, jid=None, limit=500):
        rows = self.db.q("SELECT * FROM actions WHERE (? IS NULL OR job_id=? OR job_id IS NULL) ORDER BY id LIMIT ?", (jid, jid, limit))
        return [{"id": r["id"], "sim_day": r["sim_day"], "kind": r["kind"], "name": r["name"], "step": r["step"], "status": r["status"], "idem_key": r["idem_key"],
                 "input": json.loads(r["input"]) if r["input"] else None, "output": json.loads(r["output"]) if r["output"] else None} for r in rows]
