# 5-minute demo script

Run each command in a terminal at a readable font size. Timings are approximate.

| Time | Show | Say |
|---|---|---|
| 0:00 | Title and the one-line job from the brief | "A project engineer says: chase every submittal more than a week late, update the log as vendors reply, tell me what puts the schedule at risk." |
| 0:20 | `python -m amber.cli demo late-submittals` (scroll as it prints) | Point at: 4 emails waiting for approval (SUB-013 is exactly 7 days late and correctly excluded); the simulated outage retried automatically; replies parsed into log updates; day 3 second chase for the silent vendor; final report with floats, sources and confidence. |
| 1:50 | Highlight "needs a person" lines | "An unclear reply and a silent vendor are not guessed at; they go to the PM." |
| 2:10 | `python -m amber.cli demo switchgear` | Point at: price ranker put a non-compliant bid first, spec checker caught it with the spec line; unverified bid becomes a follow-up; day 2 price change supersedes the approval and the order switches vendor. |
| 3:20 | `python -m amber.cli demo restart` | "The process is killed right after the second email is sent. A new process resumes. Four emails total, zero duplicates." Point at the recovery log line. |
| 4:05 | `python -m amber.cli demo unknown`, then `python -m pytest -q` | "A job it was never built for is escalated, not invented. 20 tests, including the MCP protocol." |
| 4:30 | Show `get_action_log` output or the README envelope | "Every action, specialist call and decision is logged; every answer has sources and a confidence." |
| 4:50 | Closing slide | "Amber Computer: any job, asks before it can't undo, never repeats itself." |
