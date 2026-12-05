"""Job templates (plans) and step handlers. A handler may return new steps, which is how plans adapt."""
import re
from datetime import date
from . import world
from .db import date_to_day, day_to_date

CONF_THRESHOLD = 0.6
HANDLERS = {}


def S(name, kind, ref, args, parent=None):
    risk = world.TOOLS[ref]["risk"] if kind == "tool" else "read"
    return {"name": name, "kind": kind, "ref": ref, "args": args, "risk": risk, "parent": parent}


def handler(name):
    def deco(fn):
        HANDLERS[name] = fn
        return fn
    return deco


def env(data, sources=None, confidence=0.9, outcome="done", new_steps=None, reason=None):
    return {"outcome": outcome, "data": data, "sources": sources or [], "confidence": confidence, "new_steps": new_steps or [], "reason": reason}


def build_plan(kind, params, job_id):
    if kind == "late_submittals":
        return [S("find_late", "tool", "list_late_submittals", {"threshold_days": params["threshold_days"]}),
                S("expand_chase", "func", "expand_chase", {"items": "$find_late.data.items", "round": 1, "reply_wait_days": params.get("reply_wait_days", 3), "max_rounds": 2}),
                S("risk_assess", "func", "risk_assess", {"items": "$find_late.data.items"}),
                S("final_report", "func", "report_late", {"items": "$find_late.data.items", "risk": "$risk_assess"})]
    if kind == "procure_package":
        item, proj = params["item"], params["project"]
        return [S("need_date", "tool", "get_activity", {"activity_id": params["needed_activity"]}),
                S("vendors", "tool", "search_vendors", {"category": item}),
                S("bids", "tool", "get_bids", {"item": item}),
                S("budget", "tool", "get_budget", {"project": proj}),
                S("compare", "specialist", "bid_comparer", {"bids": "$bids.data.bids", "budget": params["budget"] or "$budget.data.amount"}),
                S("fanout", "func", "expand_diligence", {"bids": "$bids.data.bids"}),
                S("reconcile", "func", "reconcile", {"compare": "$compare.data", "needed_on_site": "$need_date.data.needed_by", "budget_on_file": "$budget.data.amount",
                                                    "stated_budget": params["budget"]}),
                S("order", "tool", "place_order", {"vendor_id": "$reconcile.data.selected.vendor_id", "item": item, "amount": "$reconcile.data.selected.all_in",
                                                  "idem_key": f"{job_id}:order:{item}", "_why": "$reconcile.data.rationale"}),
                S("final_report", "func", "report_procure", {"reconcile": "$reconcile.data", "order": "$order.data", "deadline": params["deadline"], "item": item})]
    if kind == "schedule_risk":
        return [S("sched", "tool", "get_schedule_float", {"activity_ids": None}),
                S("final_report", "func", "report_schedule", {"rows": "$sched.data.rows", "assumption": "$sched.data.assumption"})]
    if kind == "custom":
        steps = []
        for s in params["steps"]:
            a = dict(s["args"])
            if world.TOOLS[s["tool"]]["risk"] == "irreversible" and "idem_key" not in a and "idem_key" in world.TOOLS[s["tool"]]["params"]:
                a["idem_key"] = f"{job_id}:{s['name']}"
            steps.append(S(s["name"], "tool", s["tool"], a))
        return steps + [S("final_report", "func", "report_custom", {})]
    return [S("triage", "func", "triage", {})]


# ---------------- late submittals ----------------
def chase_steps(job_id, items, rnd, wait_days, max_rounds):
    steps = []
    for it in items:
        n = it["number"]
        steps.append(S(f"draft_{n}_r{rnd}", "tool", "draft_chase_email", {"submittal": it, "round": rnd}, parent="chase"))
    for it in items:
        n = it["number"]
        steps.append(S(f"send_{n}_r{rnd}", "tool", "send_email", {"to": f"$draft_{n}_r{rnd}.data.to", "subject": f"$draft_{n}_r{rnd}.data.subject",
                      "body": f"$draft_{n}_r{rnd}.data.body", "idem_key": f"chase:{job_id}:{n}:r{rnd}"}, parent="chase"))
    for it in items:
        n = it["number"]
        steps.append(S(f"mark_{n}_r{rnd}", "tool", "update_submittal_log", {"number": n, "field": "status", "value": f"chased_r{rnd}",
                      "reason": f"chase round {rnd} sent", "_needs": [f"send_{n}_r{rnd}"]}, parent="chase"))
    steps.append(S(f"wait_r{rnd}", "func", "wait_replies", {"items": items, "round": rnd, "reply_wait_days": wait_days, "max_rounds": max_rounds}, parent="chase"))
    return steps


@handler("expand_chase")
def expand_chase(ctx, a):
    items, skipped = [], []
    for it in a["items"]:  # cross-job guard: never email the same vendor twice within 2 simulated days
        recent = ctx.db.q1("SELECT 1 FROM outbox WHERE to_addr=? AND subject LIKE ? AND sim_day>=?", (it["contact"], f"{it['number']}%", ctx.day - 2))
        (skipped if recent else items).append(it)
    steps = chase_steps(ctx.job["id"], items, a["round"], a["reply_wait_days"], a["max_rounds"])
    return env({"planned": [i["number"] for i in items], "skipped_recently_chased": [i["number"] for i in skipped]},
               [world.src("data/submittals.csv", i["number"]) for i in items], 0.95, new_steps=steps)


def parse_reply(body):
    t = body.lower()
    d = re.search(r"(\d{4}-\d{2}-\d{2})", body)
    if any(w in t for w in ("attached", "submitted today", "uploaded", "submitting today")):
        return "submitted", None, 0.9
    if d and ("will submit" in t or "by " in t):
        return "promised", d.group(1), 0.7
    return "unclear", None, 0.3


@handler("wait_replies")
def wait_replies(ctx, a):
    jid, rnd = ctx.job["id"], a["round"]
    numbers = [i["number"] for i in a["items"]]
    sent = [n for n in numbers if ctx.db.q1("SELECT 1 FROM outbox WHERE idem_key=?", (f"chase:{jid}:{n}:r{rnd}",))]
    if not sent:
        return env({"round": rnd, "sent": [], "silent": [], "replies": [], "note": "nothing was sent in this round"}, [], 1.0)
    ck = f"chased_day:{jid}:{rnd}"
    chased_day = ctx.db.kv_get(ck)
    if chased_day is None:
        chased_day = ctx.day
        ctx.db.kv_set(ck, chased_day)
    replies = ctx.db.kv_get(f"replies:{jid}", [])
    for m in ctx.db.q("SELECT * FROM inbox WHERE sim_day>=? ORDER BY id", (chased_day,)):
        key = f"reply:{jid}:{m['id']}"
        if m["related"] not in sent or ctx.db.q1("SELECT 1 FROM idem WHERE key=?", (key,)):
            continue
        cls, when, conf = parse_reply(m["body"])
        with ctx.db.tx():  # log update and 'processed' marker commit together: a restart cannot double-apply
            if cls == "submitted":
                ctx.call_tool("update_submittal_log", {"number": m["related"], "field": "received_date", "value": ctx.today.isoformat(), "reason": f"vendor reply #{m['id']}"})
                ctx.call_tool("update_submittal_log", {"number": m["related"], "field": "status", "value": "submitted", "reason": f"vendor reply #{m['id']}"})
            elif cls == "promised":
                ctx.call_tool("update_submittal_log", {"number": m["related"], "field": "promised_date", "value": when, "reason": f"vendor reply #{m['id']}"})
                ctx.call_tool("update_submittal_log", {"number": m["related"], "field": "status", "value": "promised", "reason": f"vendor reply #{m['id']}"})
            replies.append({"number": m["related"], "class": cls, "promised_date": when, "confidence": conf, "inbox_id": m["id"], "day": ctx.day, "text": m["body"]})
            ctx.db.x("INSERT INTO idem(key,result,sim_day) VALUES(?,?,?)", (key, "{}", ctx.day))
            ctx.db.kv_set(f"replies:{jid}", replies)
    responded = {r["number"] for r in replies}
    silent = [n for n in sent if n not in responded]
    result = {"round": rnd, "sent": sent, "chased_day": chased_day, "silent": silent, "replies": [r for r in replies if r["number"] in sent]}
    srcs = [world.src("inbox", f"id {r['inbox_id']}") for r in result["replies"]] or [world.src("outbox", f"round {rnd}")]
    if not silent:
        return env(result, srcs, 0.9)
    if ctx.day >= chased_day + a["reply_wait_days"]:
        if rnd < a["max_rounds"]:
            again = []
            for it in a["items"]:
                if it["number"] in silent:
                    it = dict(it, days_late=(ctx.today - date.fromisoformat(it["required_date"])).days)
                    again.append(it)
            result["escalated_to_round"] = rnd + 1
            return env(result, srcs, 0.85, new_steps=chase_steps(jid, again, rnd + 1, a["reply_wait_days"], a["max_rounds"]))
        return env(result, srcs, 0.8)
    return env(result, srcs, 0.9, outcome="waiting", reason=f"waiting on {silent} until day {chased_day + a['reply_wait_days']}")


@handler("risk_assess")
def risk_assess(ctx, a):
    ids = sorted({i["activity_id"] for i in a["items"]})
    t = world.call_tool(ctx.db, "get_schedule_float", {"activity_ids": ids})
    ctx.db.log("tool", "get_schedule_float", ctx.job["id"], ctx.step, {"activity_ids": ids}, {"rows": len(t["data"]["rows"])})
    return env(t["data"], t["sources"], t["confidence"])


@handler("report_late")
def report_late(ctx, a):
    rows = sorted(a["risk"]["data"]["rows"], key=lambda r: r["float_days"])
    waits = [v for k, v in ctx.results.items() if k.startswith("wait_r")]
    replies = [r for w in waits for r in w["data"]["replies"]]
    silent_last = waits[-1]["data"]["silent"] if waits else []
    sent = sorted({n for w in waits for n in w["data"]["sent"]})
    unclear = [r for r in replies if r["class"] == "unclear"]
    needs = [{"number": r["number"], "reason": f"reply not understood, needs a person: {r['text']!r}"} for r in unclear]
    needs += [{"number": n, "reason": "no reply after all chase rounds"} for n in silent_last]
    at_risk = [r["submittal"] for r in rows if r["rating"] == "AT_RISK"]
    watch = [r["submittal"] for r in rows if r["rating"] == "WATCH"]
    data = {"late_found": [i["number"] for i in a["items"]], "emails_sent": sent,
            "replied": [{"number": r["number"], "class": r["class"], "promised_date": r["promised_date"]} for r in replies if r["class"] != "unclear"],
            "needs_human_items": needs, "schedule_risk": rows, "at_risk": at_risk, "watch": watch, "assumption": a["risk"]["data"]["assumption"],
            "summary": f"{len(a['items'])} late submittals; chased {len(sent)}; at risk: {', '.join(at_risk) or 'none'}; watch: {', '.join(watch) or 'none'}; {len(needs)} need a person."}
    conf = min([a["risk"]["confidence"]] + [r["confidence"] for r in replies] or [0.9])
    return env(data, a["risk"]["sources"], round(min(conf, 0.9), 2))


# ---------------- procurement (conductor) ----------------
@handler("expand_diligence")
def expand_diligence(ctx, a):
    order_day = ctx.day + 2
    steps = []
    for b in a["bids"]:
        v = b["vendor_id"]
        steps += [S(f"hist_{v}", "tool", "get_vendor_history", {"vendor_id": v}, parent="fanout"),
                  S(f"spec_{v}", "specialist", "spec_checker", {"vendor_id": v, "submittal_data": b["submittal_data"]}, parent="fanout"),
                  S(f"fc_{v}", "specialist", "leadtime_forecaster", {"vendor_id": v, "history_weeks": f"$hist_{v}.data.weeks", "order_day": order_day,
                                                                     "quoted_lead_weeks": b["quoted_lead_weeks"]}, parent="fanout")]
    return env({"planned_order_day": order_day, "vendors": [b["vendor_id"] for b in a["bids"]]}, [world.src("data/procurement.json", "bids")], 0.95, new_steps=steps)


@handler("reconcile")
def reconcile(ctx, a):
    cmp, need = a["compare"], a["needed_on_site"]
    considered, disagreements, follow_ups, chosen = [], [], [], None
    notes = []
    if a["stated_budget"] is not None and a["stated_budget"] != a["budget_on_file"]:
        notes.append(f"stated budget {a['stated_budget']:.0f} differs from budget on file {a['budget_on_file']:.0f}")
    if a["stated_budget"] is None:
        notes.append(f"no budget given in the request: used the project budget on file ({a['budget_on_file']:.0f})")
    for r in cmp["ranking"]:
        v = r["vendor_id"]
        sd, fd = ctx.results[f"spec_{v}"]["data"], ctx.results[f"fc_{v}"]["data"]
        sconf, fconf = ctx.results[f"spec_{v}"]["confidence"], ctx.results[f"fc_{v}"]["confidence"]
        status = "eligible"
        if sd["compliant"] is False:
            status = "rejected_spec"
            fails = "; ".join(f"clause {c['clause']} needs {c['requirement']}, bid has {c['have']}" for c in sd["failures"])
            disagreements.append({"between": ["bid_comparer", "spec_checker"], "vendor_id": v,
                                  "detail": f"bid_comparer ranked {v} #{r['rank']} on price, but spec_checker found it non-compliant: {fails}",
                                  "evidence": [c["locator"] for c in sd["failures"]], "resolution": "spec outranks price: bid excluded"})
        elif sd["compliant"] is None:
            status = "unverified"
            miss = ", ".join(c["requirement"] for c in sd["unknown"])
            follow_ups.append(f"{v} (rank #{r['rank']}, all-in {r['all_in']:.0f}) cannot be verified: bid does not state {miss}. Ask the vendor; it would be eligible if it complies.")
        elif not r["within_budget"]:
            status = "rejected_budget"
        elif fd["delivery_p90"] > need:
            status = "rejected_schedule"
        if fd["flags"]:
            disagreements.append({"between": ["bid_comparer", "leadtime_forecaster"], "vendor_id": v, "detail": "; ".join(fd["flags"]), "evidence": [f"history_weeks/{v}"], "resolution": "forecast used instead of quote"})
        row = {"vendor_id": v, "rank_by_price": r["rank"], "all_in": r["all_in"], "status": status, "delivery_p50": fd["delivery_p50"], "delivery_p90": fd["delivery_p90"]}
        considered.append(row)
        if status == "eligible" and chosen is None:
            chosen = dict(row, spec_confidence=sconf, forecast_confidence=fconf)
    override = ctx.override
    if override:
        row = next((c for c in considered if c["vendor_id"] == override), None)
        if row:
            chosen = dict(row, human_override=True, spec_confidence=1.0, forecast_confidence=1.0)
            notes.append(f"human chose {override} (status was {row['status']})")
    srcs = [world.src("data/spec_26_23_00_synthetic.txt", "REQ lines"), world.src("data/procurement.json", "bids and history_weeks")]
    if chosen is None:
        return env({"selected": None, "considered": considered, "disagreements": disagreements, "follow_ups": follow_ups, "notes": notes,
                    "options": [c["vendor_id"] for c in considered]}, srcs, 0.3, outcome="needs_human",
                   reason="no bid passes spec, budget and schedule together; a person must choose or relax a constraint")
    conf = round(min(ctx.results["compare"]["confidence"], chosen["spec_confidence"], chosen["forecast_confidence"]), 2)
    why = (f"{chosen['vendor_id']} is the lowest all-in price ({chosen['all_in']:.0f}) among bids that meet spec, budget and schedule "
           f"(p90 delivery {chosen['delivery_p90']} vs needed {need}).")
    if disagreements:
        why += " Specialist disagreements resolved: " + " | ".join(d["detail"] for d in disagreements)
    data = {"selected": {k: chosen[k] for k in ("vendor_id", "all_in", "delivery_p50", "delivery_p90")}, "rationale": why, "considered": considered,
            "disagreements": disagreements, "follow_ups": follow_ups, "notes": notes, "human_override": bool(chosen.get("human_override"))}
    if conf < CONF_THRESHOLD:
        return env(data, srcs, conf, outcome="needs_human", reason=f"confidence {conf} below {CONF_THRESHOLD}")
    return env(data, srcs, conf)


@handler("report_procure")
def report_procure(ctx, a):
    rec, order = a["reconcile"], a["order"]
    placed = ctx.db.q1("SELECT sim_day FROM orders WHERE po=?", (order["po"],))
    day = placed["sim_day"] if placed else ctx.day
    met = None if not a["deadline"] else day <= date_to_day(a["deadline"])
    data = {"po": order["po"], "vendor_id": rec["selected"]["vendor_id"], "amount": rec["selected"]["all_in"], "ordered_on": day_to_date(day).isoformat(),
            "deadline": a["deadline"], "deadline_met": met, "delivery_forecast": {"p50": rec["selected"]["delivery_p50"], "p90": rec["selected"]["delivery_p90"]},
            "disagreements": rec["disagreements"], "follow_ups": rec["follow_ups"], "notes": rec["notes"],
            "summary": f"Ordered {order['po']} from {rec['selected']['vendor_id']} at {rec['selected']['all_in']:.0f}; delivery p50 {rec['selected']['delivery_p50']}, p90 {rec['selected']['delivery_p90']}."}
    return env(data, [world.src("orders", order["po"]), world.src("data/procurement.json", "bids")], ctx.results["reconcile"]["confidence"])


# ---------------- schedule risk / custom / unknown ----------------
@handler("report_schedule")
def report_schedule(ctx, a):
    rows = sorted(a["rows"], key=lambda r: r["float_days"])
    data = {"rows": rows, "at_risk": [r["submittal"] for r in rows if r["rating"] == "AT_RISK"], "watch": [r["submittal"] for r in rows if r["rating"] == "WATCH"],
            "assumption": a["assumption"], "summary": f"{sum(r['rating'] == 'AT_RISK' for r in rows)} at risk, {sum(r['rating'] == 'WATCH' for r in rows)} on watch of {len(rows)} activities waiting on submittals."}
    return env(data, ctx.results["sched"]["sources"], ctx.results["sched"]["confidence"])


@handler("report_custom")
def report_custom(ctx, a):
    out = {k: v["data"] for k, v in ctx.results.items() if k != "final_report"}
    srcs = [s for v in ctx.results.values() for s in v["sources"]]
    return env({"steps": out, "summary": "Custom plan composed from the tool catalog; raw step outputs attached."}, srcs, 0.6)


@handler("triage")
def triage(ctx, a):
    return env({"proposal": "Amber has no template for this job and no LLM planner is configured. It will not guess. Tools available are listed so a person can scope the job.",
                "tools": [t["name"] for t in world.catalog()]}, [world.src("tool_catalog", "world.TOOLS")], 0.0, outcome="needs_human",
               reason="job type not recognised; a person must scope it (or set ANTHROPIC_API_KEY to enable the LLM planner)")
