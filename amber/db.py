"""SQLite state store. Everything Amber knows lives here, so a restart loses nothing."""
import json, os, sqlite3, threading, time
from contextlib import contextmanager
from datetime import date, timedelta

BASE_DATE = date(2026, 12, 7)  # simulated day 0


class ToolError(Exception):
    """Transient tool or specialist failure. The engine retries these."""


class DependencySkipped(Exception):
    """A step depends on a step that was skipped (e.g. a human rejected the email)."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, goal TEXT, kind TEXT, params TEXT, plan_meta TEXT,
  status TEXT, created_day INTEGER, updated_day INTEGER, report TEXT, alerts TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS steps(
  job_id TEXT, name TEXT, ord INTEGER, kind TEXT, ref TEXT, args TEXT, risk TEXT,
  status TEXT, result TEXT, attempts INTEGER DEFAULT 0, error TEXT, parent TEXT,
  PRIMARY KEY(job_id, name));
CREATE TABLE IF NOT EXISTS actions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, sim_day INTEGER, real_ts REAL, job_id TEXT, step TEXT,
  kind TEXT, name TEXT, input TEXT, output TEXT, status TEXT, idem_key TEXT);
CREATE TABLE IF NOT EXISTS idem(key TEXT PRIMARY KEY, result TEXT, sim_day INTEGER);
CREATE TABLE IF NOT EXISTS approvals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, step TEXT, tool TEXT, description TEXT,
  payload TEXT, args_hash TEXT, status TEXT, decided_by TEXT, note TEXT, created_day INTEGER, decided_day INTEGER);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER, type TEXT, payload TEXT, applied INTEGER DEFAULT 0);
-- simulated project world
CREATE TABLE IF NOT EXISTS submittals(
  number TEXT PRIMARY KEY, description TEXT, vendor TEXT, contact TEXT, spec_section TEXT,
  required_date TEXT, received_date TEXT, promised_date TEXT, status TEXT, activity_id TEXT, src_row INTEGER);
CREATE TABLE IF NOT EXISTS log_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT, field TEXT, old TEXT, new TEXT, reason TEXT, sim_day INTEGER);
CREATE TABLE IF NOT EXISTS activities(id TEXT PRIMARY KEY, name TEXT, needed_by TEXT, review_days INTEGER);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, idem_key TEXT UNIQUE, to_addr TEXT, subject TEXT, body TEXT, sim_day INTEGER);
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, from_addr TEXT, related TEXT, body TEXT, sim_day INTEGER);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, idem_key TEXT UNIQUE, po TEXT, vendor_id TEXT, item TEXT, amount REAL, sim_day INTEGER);
CREATE TABLE IF NOT EXISTS vendors(id TEXT PRIMARY KEY, name TEXT, category TEXT, contact TEXT);
CREATE TABLE IF NOT EXISTS bids(
  vendor_id TEXT, item TEXT, price REAL, freight REAL, freight_included INTEGER,
  quoted_lead_weeks INTEGER, submittal_data TEXT, PRIMARY KEY(vendor_id, item));
CREATE TABLE IF NOT EXISTS vendor_history(vendor_id TEXT, weeks REAL);
CREATE TABLE IF NOT EXISTS budgets(project TEXT PRIMARY KEY, amount REAL);
"""


class DB:
    def __init__(self, path=None):
        self.path = path or os.environ.get("AMBER_DB", "amber_state.db")
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.lock = threading.RLock()
        self._depth = 0

    @contextmanager
    def tx(self):
        with self.lock:
            if self._depth > 0:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
                self.conn.execute("COMMIT")
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            finally:
                self._depth = 0

    def q(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def q1(self, sql, params=()):
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def x(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params)

    # key/value + simulated clock
    def kv_get(self, k, default=None):
        r = self.q1("SELECT v FROM kv WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def kv_set(self, k, v):
        self.x("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))

    def sim_day(self):
        return int(self.kv_get("sim_day", 0))

    def today(self):
        return day_to_date(self.sim_day())

    def log(self, kind, name, job_id=None, step=None, input=None, output=None, status="ok", idem_key=None):
        def dump(o):
            s = json.dumps(o, default=str)
            return s if len(s) < 6000 else s[:6000] + "...[truncated]"
        self.x("INSERT INTO actions(sim_day,real_ts,job_id,step,kind,name,input,output,status,idem_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (self.sim_day(), time.time(), job_id, step, kind, name, dump(input), dump(output), status, idem_key))


def day_to_date(d):
    return BASE_DATE + timedelta(days=int(d))


def date_to_day(s):
    return (date.fromisoformat(s) - BASE_DATE).days
