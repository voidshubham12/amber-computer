"""Mock vertical agents. Each declares an input/output schema; Amber validates every response.

They are rule-based stand-ins (no LLM): the contract (schema, sources, confidence, needs_human) is what a real
Track 03 specialist would have to meet, so swapping one in does not change the conductor."""
import re
from pathlib import Path
from datetime import timedelta
from .db import ToolError, day_to_date

DATA = Path(__file__).parent / "data"
SPECIALISTS = {}


def specialist(name, description, inputs, outputs):
    def deco(fn):
        SPECIALISTS[name] = {"name": name, "description": description, "input": inputs, "output": outputs, "fn": fn, "version": "mock-1.0"}
        return fn
    return deco


def catalog():
    return [{k: v for k, v in s.items() if k != "fn"} for s in SPECIALISTS.values()]


def call(db, name, args):
    s = SPECIALISTS[name]
    missing = [k for k in s["input"] if k not in args]
    if missing:
        raise ValueError(f"{name}: missing input {missing}")
    out = s["fn"](**args)
    faulty = db.kv_get(f"faulty:{name}", 0)  # test hook: make a specialist return garbage N times
    if faulty > 0:
        db.kv_set(f"faulty:{name}", faulty - 1)
        out = {"result": {"oops": True}, "confidence": 7.0, "sources": []}
    validate(name, out)
    return {"data": out["result"], "sources": out["sources"], "confidence": out["confidence"],
            "specialist": {"name": name, "version": s["version"]}, "needs_human": out.get("needs_human", False)}


def validate(name, out):
    s = SPECIALISTS[name]
    ok = isinstance(out, dict) and isinstance(out.get("result"), dict) and all(k in out["result"] for k in s["output"])
    ok = ok and isinstance(out.get("confidence"), (int, float)) and 0 <= out["confidence"] <= 1
    ok = ok and isinstance(out.get("sources"), list) and len(out["sources"]) > 0
    if not ok:
        raise ToolError(f"{name}: response failed schema validation (needs {s['output']}, confidence in [0,1], sources)")


@specialist("bid_comparer", "Rank bids by all-in price against a budget.", ["bids", "budget"], ["ranking"])
def bid_comparer(bids, budget):
    rows = []
    for b in bids:
        all_in = b["price"] + (0 if b["freight_included"] else b["freight"])
        flags = []
        if not b["freight_included"]:
            flags.append(f"freight excluded from quote (+{b['freight']:.0f} added)")
        if all_in > budget * 0.98 and all_in <= budget:
            flags.append("within 2% of budget: thin margin")
        rows.append({"vendor_id": b["vendor_id"], "all_in": all_in, "within_budget": all_in <= budget, "quoted_lead_weeks": b["quoted_lead_weeks"], "flags": flags})
    rows.sort(key=lambda r: r["all_in"])
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return {"result": {"ranking": rows, "budget": budget, "note": "Ranks on price only. Does not check the spec."},
            "sources": [{"document": "data/procurement.json", "locator": f"bids/{b['vendor_id']}"} for b in bids], "confidence": 0.85}


@specialist("spec_checker", "Check a bid's submittal data against the spec excerpt.", ["vendor_id", "submittal_data"], ["compliant", "checks"])
def spec_checker(vendor_id, submittal_data):
    path = "data/spec_26_23_00_synthetic.txt"
    checks, failures, unknown = [], [], []
    for n, line in enumerate((DATA / "spec_26_23_00_synthetic.txt").read_text().splitlines(), 1):
        m = re.match(r"^(\S+)\s+REQ\s+(\w+)\s+(==|>=|<=|in)\s+(.+)$", line)
        if not m:
            continue
        clause, key, op, want = m.groups()
        have = submittal_data.get(key)
        c = {"clause": clause, "requirement": f"{key} {op} {want}", "have": have, "locator": f"{path}:L{n}"}
        if have is None:
            c["ok"] = None; unknown.append(c)
        else:
            if op == "==":
                w = {"true": True, "false": False}.get(want.lower()) if want.lower() in ("true", "false") else (float(want) if want.replace('.', '').isdigit() else want)
                c["ok"] = have == w
            elif op == ">=":
                c["ok"] = float(have) >= float(want)
            elif op == "<=":
                c["ok"] = float(have) <= float(want)
            else:
                c["ok"] = str(have) in want.split("|")
            if not c["ok"]:
                failures.append(c)
        checks.append(c)
    compliant = False if failures else (None if unknown else True)
    return {"result": {"vendor_id": vendor_id, "compliant": compliant, "checks": checks, "failures": failures, "unknown": unknown},
            "sources": [{"document": path, "locator": c["locator"]} for c in checks] or [{"document": path, "locator": "all"}],
            "confidence": 0.95 if compliant is not None else 0.4, "needs_human": compliant is None}


def _quantile(xs, q):
    xs = sorted(xs); k = (len(xs) - 1) * q; f = int(k); c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


@specialist("leadtime_forecaster", "Delivery-date range from a vendor's own history (p10/p50/p90).", ["vendor_id", "history_weeks", "order_day", "quoted_lead_weeks"], ["p10_weeks", "p50_weeks", "p90_weeks"])
def leadtime_forecaster(vendor_id, history_weeks, order_day, quoted_lead_weeks):
    n = len(history_weeks)
    p10, p50, p90 = (_quantile(history_weeks, q) for q in (0.1, 0.5, 0.9))
    note = None
    if n < 5:  # too little history for honest quantiles: widen the range and say so
        p10, p90, note = p10 * 0.85, p90 * 1.25, f"only {n} past orders: range widened and confidence lowered"
    flags = []
    if quoted_lead_weeks < p10:
        flags.append(f"quoted {quoted_lead_weeks} wk is faster than this vendor's own p10 ({p10:.1f} wk)")
    d = lambda w: day_to_date(order_day + round(w * 7)).isoformat()
    return {"result": {"vendor_id": vendor_id, "n_history": n, "p10_weeks": round(p10, 1), "p50_weeks": round(p50, 1), "p90_weeks": round(p90, 1),
                       "delivery_p10": d(p10), "delivery_p50": d(p50), "delivery_p90": d(p90), "flags": flags, "note": note},
            "sources": [{"document": "data/procurement.json", "locator": f"history_weeks/{vendor_id}"}],
            "confidence": 0.8 if n >= 5 else 0.45}
