"""Turn a plain-English job into a job kind plus parameters.

1. Rules recognise the job types Amber has templates for (cheap, deterministic, no model call).
2. Anything else goes to an LLM planner (if an API key is set) that may only compose steps from the real tool
   catalog; its plan is validated before use. Without a key, unknown jobs are escalated to a human, never guessed."""
import json, os, re
from . import world

KNOWN = ("late_submittals", "procure_package", "schedule_risk", "custom", "unknown")


def _money(text):
    m = re.search(r"budget\s*(?:of|is|:)?\s*(?:usd|\$)?\s*([\d][\d,]*(?:\.\d+)?)\s*(k|m)?\b", text, re.I)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    return v * {"k": 1e3, "m": 1e6}.get((m.group(2) or "").lower(), 1)


def rules(goal):
    g = goal.lower()
    if "submittal" in g and re.search(r"late|overdue|chase|behind", g):
        th = 7
        if m := re.search(r"(\d+)\s*days?", g):
            th = int(m.group(1))
        elif "two weeks" in g or "2 weeks" in g:
            th = 14
        return {"kind": "late_submittals", "params": {"threshold_days": th}, "planner": "rules", "confidence": 0.9,
                "why": f"mentions submittals plus lateness; 'more than' read as > {th} days"}
    if "switchgear" in g:
        project = (m.group(1).title() if (m := re.search(r"project\s+(\w+)", g)) else "Alpha")
        deadline = m.group(1) if (m := re.search(r"(\d{4}-\d{2}-\d{2})", g)) else None
        budget = _money(goal)
        why = "switchgear purchase"
        if budget is None:
            why += "; no numeric budget in the request, so the project budget on file will be used and flagged"
        return {"kind": "procure_package", "planner": "rules", "confidence": 0.85 if deadline else 0.6, "why": why,
                "params": {"item": "switchgear_480v", "project": f"Project {project}", "deadline": deadline, "budget": budget, "needed_activity": "ACT-300"}}
    if re.search(r"schedule|float|at risk|critical path", g):
        return {"kind": "schedule_risk", "params": {}, "planner": "rules", "confidence": 0.75, "why": "schedule-risk question"}
    return {"kind": "unknown", "params": {}, "planner": "rules", "confidence": 0.0, "why": "no template matches this job"}


def validate_custom(steps):
    """Reject any LLM plan that is not made only of real tools, valid arguments and earlier-step references."""
    if not isinstance(steps, list) or not (1 <= len(steps) <= 12):
        return "plan must be 1-12 steps"
    seen = set()
    for s in steps:
        if not isinstance(s, dict) or {"name", "tool", "args"} - set(s):
            return "each step needs name, tool, args"
        if s["name"] in seen or not re.fullmatch(r"[A-Za-z0-9_]+", s["name"]):
            return f"bad or duplicate step name {s['name']!r}"
        if s["tool"] not in world.TOOLS:
            return f"unknown tool {s['tool']!r}"
        extra = set(s["args"]) - set(world.TOOLS[s["tool"]]["params"])
        if extra:
            return f"{s['tool']}: unknown args {sorted(extra)}"
        for v in json.dumps(s["args"]).split('"'):
            if v.startswith("$") and v[1:].split(".")[0] not in seen:
                return f"reference {v!r} does not point at an earlier step"
        seen.add(s["name"])
    return None


def llm_plan(goal, llm):
    prompt = ("You plan work for a construction project engineer's agent. Use ONLY these tools; never invent tools, vendors or data.\n"
              f"TOOLS: {json.dumps(world.catalog())}\n"
              f"JOB: {goal}\n"
              'Reply with JSON only: {"steps":[{"name":"snake_case","tool":"<tool>","args":{...},"why":"..."}],"can_complete":true|false,"missing":"what a human must supply"}. '
              'Refer to earlier results as "$stepname.data.field". If the job cannot be done with these tools, set can_complete false.')
    try:
        out = json.loads(llm(prompt))
    except Exception as e:  # unparseable output is a failure to plan, not something to guess around
        return None, f"LLM plan unparseable: {e}"
    if not out.get("can_complete", False):
        return None, out.get("missing", "LLM says the job cannot be done with available tools")
    err = validate_custom(out.get("steps"))
    if err:
        return None, f"LLM plan rejected: {err}"
    return {"kind": "custom", "params": {"steps": out["steps"]}, "planner": "llm", "confidence": 0.6, "why": "composed from tool catalog by LLM, validated"}, None


def plan(goal, llm=None):
    p = rules(goal)
    if p["kind"] != "unknown":
        return p
    if llm is not None:
        lp, err = llm_plan(goal, llm)
        if lp:
            return lp
        p["why"] = f"no template; {err}"
    return p


def anthropic_llm():
    """Returns a callable(prompt)->str using the Anthropic API, or None if no key/SDK."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    client, model = anthropic.Anthropic(), os.environ.get("AMBER_MODEL", "claude-sonnet-5-5")
    def call(prompt):
        r = client.messages.create(model=model, max_tokens=1500, messages=[{"role": "user", "content": prompt}])
        return r.content[0].text
    return call
