"""Amber Computer as an MCP server (stdio). Other agents call these tools; every reply is the same JSON envelope:
{job_id, status, result, sources[], confidence, needs_human, reasons[], pending_approvals[], ...}."""
import os
from mcp.server.fastmcp import FastMCP
from .engine import Engine
from . import world, specialists, planner

mcp = FastMCP("amber-computer")
_engine = None
HERE = os.path.dirname(__file__)


def eng():
    global _engine
    if _engine is None:
        _engine = Engine()
    return _engine


@mcp.tool()
def submit_job(goal: str, params: dict | None = None, scenario: str | None = None) -> dict:
    """Give Amber a construction job in plain English. It plans, acts (irreversible actions wait for approval) and returns the envelope.
    scenario: optional name of a simulated event feed: 'late_submittals' or 'switchgear'."""
    path = os.path.join(HERE, "data", f"scenario_{scenario}.json") if scenario else None
    return eng().submit_job(goal, params, path, llm=planner.anthropic_llm())


@mcp.tool()
def get_job_status(job_id: str) -> dict:
    """Current envelope for a job: status, partial or final result, sources, confidence, what needs a human."""
    return eng().envelope(job_id)


@mcp.tool()
def list_pending_approvals(job_id: str | None = None) -> list:
    """Irreversible actions (emails, orders) waiting for a human yes/no."""
    return eng().pending_approvals(job_id)


@mcp.tool()
def approve_action(approval_id: int, approve: bool = True, by: str = "human", note: str = "") -> dict:
    """Approve or reject one pending irreversible action. The approval is bound to the exact arguments shown."""
    return eng().approve(approval_id, approve, by, note)


@mcp.tool()
def resolve_decision(job_id: str, step: str, choice: str, by: str = "human") -> dict:
    """Answer a step that stopped for a person, e.g. choose a vendor_id for 'reconcile', or 'retry' for a failed tool."""
    return eng().resolve_step(job_id, step, choice, by)


@mcp.tool()
def advance_time(days: int = 1) -> list:
    """Move the simulated clock forward; scheduled events (vendor replies, price changes, outages) arrive and jobs resume."""
    e = eng(); e.tick(days)
    return [e.envelope(j["id"]) for j in e.db.q("SELECT id FROM jobs ORDER BY created_day")]


@mcp.tool()
def get_action_log(job_id: str | None = None, limit: int = 200) -> list:
    """Every action, specialist call, approval, event and decision, in order."""
    return eng().action_log(job_id, limit)


@mcp.tool()
def cancel_job(job_id: str, by: str = "human") -> dict:
    """Stop a job. Actions already taken stay in the log."""
    return eng().cancel_job(job_id, by)


@mcp.tool()
def list_capabilities() -> dict:
    """Job types Amber has plans for, plus the tools and specialists it can call (with risk levels and schemas)."""
    return {"job_types": ["late_submittals", "procure_package", "schedule_risk", "custom (LLM-composed from tools, needs ANTHROPIC_API_KEY)"],
            "tools": world.catalog(), "specialists": specialists.catalog()}


if __name__ == "__main__":
    mcp.run()
