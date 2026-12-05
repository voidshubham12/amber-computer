# Amber Computer: a general-purpose construction agent (Track 01, Amber General Intelligence)

Give it a job in plain English. It plans the steps, calls tools and specialist agents, **asks a person before anything
that cannot be undone**, logs every action, and keeps its own state in SQLite so it can wait for days and resume after a
crash **without repeating itself**. It is an MCP server, so another agent (Amber) can call it directly.

> **All project data in this repo is synthetic** (vendors, prices, specs, lead-time histories). Vendor names are
> labelled "(synthetic)", email domains are `.example.test`, and the spec is a short invented excerpt. Nothing is a real
> vendor, product or model number. The specialists are rule-based mocks that obey the same contract a real one must.

## Run it (about 2 minutes)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # mcp (1.x) and pytest; no API key needed for the demos
python -m pytest -q                         # 20 tests, about 2 s

python -m amber.cli demo late-submittals    # job 1.1 + 1.3: chase late submittals over 6 simulated days
python -m amber.cli demo switchgear         # job 1.2: conductor, specialist disagreement, price change mid-job
python -m amber.cli demo restart            # kill the process mid-job, restart, no duplicate emails
python -m amber.cli demo unknown            # a job it was not built for: escalates, does not guess
python -m amber.cli bench                   # wall time, actions, tokens, cost per run
python -m amber.cli serve                   # MCP server over stdio
```

Connect from an MCP client (Claude Desktop, or Amber):

```json
{"mcpServers": {"amber-computer": {"command": "python", "args": ["-m", "amber.mcp_server"], "cwd": "/path/to/amber-computer",
  "env": {"AMBER_DB": "/path/to/amber_state.db"}}}}
```

MCP tools: `submit_job`, `get_job_status`, `list_pending_approvals`, `approve_action`, `resolve_decision`,
`advance_time`, `get_action_log`, `cancel_job`, `list_capabilities`.

## The output envelope (every tool call returns this)

```json
{"job_id": "job-1a2b3c4d", "status": "awaiting_approval|waiting|needs_human|done|...",
 "result": {"...": "structured result or partial progress"},
 "sources": [{"document": "data/submittals.csv", "locator": "row 2 (SUB-011)"}],
 "confidence": 0.8, "needs_human": true, "reasons": ["approval needed: Send email to ..."],
 "pending_approvals": [{"approval_id": 1, "description": "...", "payload": {"args": {}, "rationale": "..."}}],
 "alerts": [], "plan": {"planner": "rules", "why": "..."}, "steps": [{"name": "find_late", "status": "done"}]}
```

## How it works

| Requirement from the brief | What Amber does | Where |
|---|---|---|
| Any job, planned from plain English | Rules recognise 3 job types (late submittals, procurement package, schedule risk). Anything else goes to an LLM planner that may only compose steps from the real tool catalog; the plan is validated (real tools, valid args, references to earlier steps) or rejected. With no API key, unknown jobs are escalated, never guessed. | `planner.py` |
| Plans that adapt | Handlers return new steps (one chase per late vendor; a second chase round for silent vendors; per-bid diligence). Price change mid-job triggers a replan. | `jobs.py`, `engine.replan` |
| Ask before irreversible actions | Tools are tagged `read`, `reversible`, `irreversible`. Emails and orders stop in `pending_approval`. The approval is bound to a hash of the exact arguments: if they change, the old approval is superseded and a new one requested. Approvals are requested in a batch. A model-written plan cannot bypass this, because risk comes from the tool registry. | `engine._exec` |
| Never repeat an action | Idempotency key per logical action, checked in the engine **and** inside the tool (defence in depth). A crash after an email is sent but before it is recorded re-runs the step; the tool returns the existing message. | `engine.py`, `world.py` |
| Survive restarts | Plan, step status, results, approvals, events, clock and logs are in SQLite. On start, steps left `running` are re-run. `demo restart` kills the process with exit code 137 mid-job. | `db.py` |
| Days, not minutes | Simulated clock plus event feed: late replies, schedule slips, price changes, outages. | `engine.tick`, `data/scenario_*.json` |
| Recover from failures | Tool errors retry 3 times per run, up to 6 in total, then a person is asked. Specialist output that fails schema validation is rejected and retried. | `engine._exec`, `specialists.validate` |
| Work with specialists, catch disagreements | `bid_comparer`, `spec_checker`, `leadtime_forecaster` each declare input/output schemas. The reconciler cross-checks them: e.g. the price ranker puts a non-compliant bid first, the spec checker rejects it, and the disagreement is recorded with evidence. | `specialists.py`, `jobs.reconcile` |
| Know when to ask | Low confidence, unparseable vendor replies, no feasible bid, repeated tool failure: `needs_human` with reasons, plus `resolve_decision` to answer. | `engine.envelope` |
| Honest ranges, not guesses | Lead time as p10/p50/p90 from the vendor's own history; with fewer than 5 past orders the range is widened and confidence lowered. | `specialists.leadtime_forecaster` |
| Sources and confidence everywhere | Every tool and specialist returns `sources` (file and row or line) and `confidence`. | `world.py` |
| A trail a PM can follow | Append-only `actions` table: every tool call, specialist call, approval, event, decision, retry and recovery. | `get_action_log` |

## Known limits (honest list)

- Specialists are rule-based mocks, not LLMs. The conductor only depends on their declared contract.
- Vendor replies are parsed with simple rules; anything unclear is escalated to a person rather than guessed.
- The LLM planner path is **validated with a stub in tests but has not been run against the live API**. No cost or latency
  is claimed for it. Set `ANTHROPIC_API_KEY` (and optionally `AMBER_MODEL`, default `claude-sonnet-5-5`; `pip install anthropic`) to enable it.
- An approval authorises exact arguments. If the outside world changes without Amber hearing about it (e.g. a vendor
  silently changes a price), the order can still go out at the approved amount and the vendor would have to reject it.
  Price changes that arrive through the event feed trigger a replan.
- Single process, single SQLite file; no multi-user auth on the MCP server.
- Float assumes a 5-day reply wait when a vendor has neither replied nor promised a date; this is stated in every report.

## Models, cost and response time

| Run | Models | LLM tokens | Cost | Wall time (measured, this machine) | Actions logged |
|---|---|---|---|---|---|
| Late submittals, 6 simulated days | none (rules + mock specialists) | 0 | $0 | about 0.07 s | 53 |
| Switchgear package with a mid-job price change | none | 0 | $0 | about 0.05 s | 48 |
| Unknown job with LLM planner (optional) | `claude-sonnet-5-5` via `AMBER_MODEL` | not measured | not measured | not measured | n/a |

The demos make no model calls. Real cost appears only when vendor-email parsing, the specialists or the LLM planner are
swapped for model-backed versions.

## Layout

```
amber/db.py          SQLite schema, simulated clock, action log
amber/world.py       synthetic project world + tool registry (risk levels, sources, confidence)
amber/specialists.py mock vertical agents with schemas and validation
amber/planner.py     rules + validated LLM planner
amber/jobs.py        job templates and step handlers
amber/engine.py      executor: approvals, idempotency, retries, replanning, recovery, envelope
amber/mcp_server.py  MCP server
amber/cli.py         demos, bench, serve
amber/data/          synthetic data and event scenarios
tests/               20 tests (approval gate, duplicates, outages, restart, disagreements, MCP protocol)
```
