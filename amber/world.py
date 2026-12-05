"""The simulated project world and the tool layer Amber acts through.

Every tool returns {"data", "sources", "confidence"}. Sources name the document and the row or line
the answer came from. All project data is SYNTHETIC (see amber/data)."""
import csv, json
from pathlib import Path
from .db import ToolError, date_to_day, day_to_date
from datetime import date, timedelta

DATA = Path(__file__).parent / "data"
ASSUMED_REPLY_WAIT_DAYS = 5  # assumption used only when a vendor has neither replied nor promised a date


def seed(db):
    if db.q1("SELECT 1 FROM submittals LIMIT 1"):
        return
    with db.tx():
        with open(DATA / "submittals.csv", newline="") as f:
            for i, r in enumerate(csv.DictReader(f), start=2):
                db.x("INSERT INTO submittals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (r["number"], r["description"], r["vendor"], r["contact"], r["spec_section"], r["required_date"],
                      r["received_date"] or None, None, r["status"], r["activity_id"], i))
        for a in json.loads((DATA / "activities.json").read_text()):
            db.x("INSERT INTO activities VALUES(?,?,?,?)", (a["id"], a["name"], a["needed_by"], a["review_days"]))
        p = json.loads((DATA / "procurement.json").read_text())
        for v in p["vendors"]:
            db.x("INSERT INTO vendors VALUES(?,?,?,?)", (v["id"], v["name"], v["category"], v["contact"]))
        for b in p["bids"]:
            db.x("INSERT INTO bids VALUES(?,?,?,?,?,?,?)", (b["vendor_id"], b["item"], b["price"], b["freight"],
                 int(b["freight_included"]), b["quoted_lead_weeks"], json.dumps(b["submittal_data"])))
        for vid, ws in p["history_weeks"].items():
            for w in ws:
                db.x("INSERT INTO vendor_history VALUES(?,?)", (vid, w))
        for k, v in p["budgets"].items():
            db.x("INSERT INTO budgets VALUES(?,?)", (k, v))


def src(doc, loc):
    return {"document": doc, "locator": loc}


def _maybe_fail(db, tool):
    n = db.kv_get(f"fail:{tool}", 0)
    if n > 0:
        db.kv_set(f"fail:{tool}", n - 1)
        raise ToolError(f"{tool}: 503 simulated outage")


TOOLS = {}


def tool(name, risk, description, params):
    def deco(fn):
        TOOLS[name] = {"name": name, "risk": risk, "description": description, "params": params, "fn": fn}
        return fn
    return deco


def call_tool(db, name, args):
    if name not in TOOLS:
        raise KeyError(f"unknown tool {name}")
    t = TOOLS[name]
    extra = set(args) - set(t["params"])
    if extra:
        raise ValueError(f"{name}: unexpected args {sorted(extra)}")
    _maybe_fail(db, name)
    return t["fn"](db, **args)


def catalog():
    return [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS.values()]


@tool("list_late_submittals", "read", "Open submittals more than N days past their required date.", {"threshold_days": "int"})
def list_late_submittals(db, threshold_days=7):
    today = db.today()
    items = []
    for r in db.q("SELECT * FROM submittals WHERE received_date IS NULL ORDER BY number"):
        late = (today - date.fromisoformat(r["required_date"])).days
        if late > threshold_days:
            items.append({"number": r["number"], "description": r["description"], "vendor": r["vendor"], "contact": r["contact"],
                          "required_date": r["required_date"], "days_late": late, "activity_id": r["activity_id"]})
    return {"data": {"as_of": today.isoformat(), "threshold_days": threshold_days, "items": items},
            "sources": [src("data/submittals.csv", f"row {db.q1('SELECT src_row FROM submittals WHERE number=?', (i['number'],))['src_row']} ({i['number']})") for i in items],
            "confidence": 0.98}


@tool("draft_chase_email", "read", "Draft a chase email for a late submittal (no sending).", {"submittal": "object", "round": "int"})
def draft_chase_email(db, submittal, round=1):
    s = submittal
    tone = "a friendly reminder" if round == 1 else "a second request"
    body = (f"Hello,\n\nThis is {tone}: submittal {s['number']} ({s['description']}) was due {s['required_date']} and is now "
            f"{s['days_late']} days late. Please send it, or tell us the date you will, by reply.\n\nThank you,\nProject team")
    return {"data": {"to": s["contact"], "subject": f"{s['number']} {s['description']}: submittal overdue (request {round})", "body": body},
            "sources": [src("data/submittals.csv", s["number"])], "confidence": 0.95}


@tool("send_email", "irreversible", "Send an email. Cannot be unsent.", {"to": "str", "subject": "str", "body": "str", "idem_key": "str"})
def send_email(db, to, subject, body, idem_key):
    with db.tx():
        row = db.q1("SELECT id FROM outbox WHERE idem_key=?", (idem_key,))
        if row:  # defence in depth: the world itself refuses to send the same logical email twice
            return {"data": {"message_id": row["id"], "deduplicated": True}, "sources": [src("outbox", f"id {row['id']}")], "confidence": 1.0}
        cur = db.x("INSERT INTO outbox(idem_key,to_addr,subject,body,sim_day) VALUES(?,?,?,?,?)", (idem_key, to, subject, body, db.sim_day()))
        return {"data": {"message_id": cur.lastrowid, "deduplicated": False}, "sources": [src("outbox", f"id {cur.lastrowid}")], "confidence": 1.0}


@tool("update_submittal_log", "reversible", "Change one field in the submittal log (old value kept, so it can be undone).",
      {"number": "str", "field": "str", "value": "str", "reason": "str"})
def update_submittal_log(db, number, field, value, reason=""):
    if field not in ("status", "received_date", "promised_date"):
        raise ValueError(f"field {field} not editable")
    with db.tx():
        r = db.q1(f"SELECT {field} AS v FROM submittals WHERE number=?", (number,))
        if r is None:
            raise ValueError(f"unknown submittal {number}")
        db.x(f"UPDATE submittals SET {field}=? WHERE number=?", (value, number))
        db.x("INSERT INTO log_changes(number,field,old,new,reason,sim_day) VALUES(?,?,?,?,?,?)", (number, field, r["v"], value, reason, db.sim_day()))
    return {"data": {"number": number, "field": field, "old": r["v"], "new": value}, "sources": [src("data/submittals.csv", number)], "confidence": 1.0}


@tool("read_inbox", "read", "Vendor replies that arrived on or after a day.", {"since_day": "int", "related": "str"})
def read_inbox(db, since_day=0, related=None):
    rows = db.q("SELECT * FROM inbox WHERE sim_day>=? ORDER BY id", (since_day,))
    out = [dict(r) for r in rows if related is None or r["related"] == related]
    return {"data": {"messages": out}, "sources": [src("inbox", f"id {m['id']}") for m in out], "confidence": 1.0}


@tool("get_activity", "read", "One schedule activity.", {"activity_id": "str"})
def get_activity(db, activity_id):
    r = db.q1("SELECT * FROM activities WHERE id=?", (activity_id,))
    if r is None:
        raise ValueError(f"unknown activity {activity_id}")
    return {"data": dict(r), "sources": [src("data/activities.json", activity_id)], "confidence": 0.95}


@tool("get_schedule_float", "read", "Float for every activity that waits on a submittal.", {"activity_ids": "list"})
def get_schedule_float(db, activity_ids=None):
    today = db.today()
    rows = []
    for s in db.q("SELECT * FROM submittals ORDER BY number"):
        if activity_ids and s["activity_id"] not in activity_ids:
            continue
        a = db.q1("SELECT * FROM activities WHERE id=?", (s["activity_id"],))
        if a is None or s["status"] == "approved":
            continue
        if s["received_date"]:
            ready, basis, conf = date.fromisoformat(s["received_date"]), "received", 0.9
        elif s["promised_date"]:
            ready, basis, conf = date.fromisoformat(s["promised_date"]), "promised", 0.7
        else:
            ready, basis, conf = today + timedelta(days=ASSUMED_REPLY_WAIT_DAYS), "assumed_reply_wait", 0.5
        done = ready + timedelta(days=a["review_days"])
        flt = (date.fromisoformat(a["needed_by"]) - done).days
        rows.append({"submittal": s["number"], "activity_id": a["id"], "activity": a["name"], "needed_by": a["needed_by"],
                     "expected_approval": done.isoformat(), "float_days": flt, "basis": basis, "confidence": conf,
                     "rating": "AT_RISK" if flt < 0 else ("WATCH" if flt < 7 else "OK")})
    return {"data": {"as_of": today.isoformat(), "rows": rows, "assumption": f"{ASSUMED_REPLY_WAIT_DAYS}-day reply wait when no reply or promise exists"},
            "sources": [src("data/activities.json", r["activity_id"]) for r in rows] + [src("data/submittals.csv", r["submittal"]) for r in rows],
            "confidence": min([r["confidence"] for r in rows] or [0.9])}


@tool("search_vendors", "read", "Vendors for a category.", {"category": "str"})
def search_vendors(db, category):
    rows = [dict(r) for r in db.q("SELECT * FROM vendors WHERE category=? ORDER BY id", (category,))]
    return {"data": {"vendors": rows}, "sources": [src("data/procurement.json", f"vendors/{r['id']}") for r in rows], "confidence": 0.95}


@tool("get_bids", "read", "Bids received for an item.", {"item": "str"})
def get_bids(db, item):
    rows = []
    for r in db.q("SELECT * FROM bids WHERE item=? ORDER BY vendor_id", (item,)):
        d = dict(r); d["submittal_data"] = json.loads(d["submittal_data"]); d["freight_included"] = bool(d["freight_included"]); rows.append(d)
    return {"data": {"bids": rows}, "sources": [src("data/procurement.json", f"bids/{r['vendor_id']}") for r in rows], "confidence": 0.95}


@tool("get_budget", "read", "Approved budget for a project.", {"project": "str"})
def get_budget(db, project):
    r = db.q1("SELECT amount FROM budgets WHERE project=?", (project,))
    if r is None:
        raise ValueError(f"no budget on file for {project}")
    return {"data": {"project": project, "amount": r["amount"]}, "sources": [src("data/procurement.json", f"budgets/{project}")], "confidence": 0.95}


@tool("get_vendor_history", "read", "Past lead times (weeks) for a vendor.", {"vendor_id": "str"})
def get_vendor_history(db, vendor_id):
    ws = [r["weeks"] for r in db.q("SELECT weeks FROM vendor_history WHERE vendor_id=? ORDER BY rowid", (vendor_id,))]
    return {"data": {"vendor_id": vendor_id, "weeks": ws}, "sources": [src("data/procurement.json", f"history_weeks/{vendor_id}")], "confidence": 0.9}


@tool("place_order", "irreversible", "Place a purchase order. Cannot be undone.", {"vendor_id": "str", "item": "str", "amount": "float", "idem_key": "str"})
def place_order(db, vendor_id, item, amount, idem_key):
    with db.tx():
        row = db.q1("SELECT po FROM orders WHERE idem_key=?", (idem_key,))
        if row:
            return {"data": {"po": row["po"], "deduplicated": True}, "sources": [src("orders", row["po"])], "confidence": 1.0}
        cur = db.x("INSERT INTO orders(idem_key,po,vendor_id,item,amount,sim_day) VALUES(?,?,?,?,?,?)", (idem_key, "pending", vendor_id, item, amount, db.sim_day()))
        po = f"PO-SYN-{cur.lastrowid:04d}"
        db.x("UPDATE orders SET po=? WHERE id=?", (po, cur.lastrowid))
        return {"data": {"po": po, "deduplicated": False}, "sources": [src("orders", po)], "confidence": 1.0}


def update_bid_price(db, vendor_id, item, price):
    r = db.q1("SELECT price FROM bids WHERE vendor_id=? AND item=?", (vendor_id, item))
    db.x("UPDATE bids SET price=? WHERE vendor_id=? AND item=?", (price, vendor_id, item))
    return r["price"] if r else None
