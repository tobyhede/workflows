"""The decide job's last step: always leaves the fire job a finished decision, and writes the run's summary line.

It writes the "decision-failed" skip first, so that if anything below breaks, that skip is what the fire job sees; the
valid decision then replaces it. For a Push fire, the summary line says the request is waiting for pushes to settle:
the settle job decides whether it is sent, and writes that line.

Inputs, all environment variables: FIRST and SECOND (the decisions before and after the membership lookup) and the
runner's GITHUB_OUTPUT and GITHUB_STEP_SUMMARY.
Python's standard library only (3.10 features); tests/test_report.py runs this file.
"""

import json
import os
from typing import Any

from helpers import error, output, report_summary, summary

FAILED = '{"decision":"skip","reason":"decision-failed"}'
# The skips that mean the workflow is set up wrongly or could not check, each with the error annotation it gets.
ERRORS = {
    "membership-lookup-failed": "Team membership could not be checked, so no review was requested",
    "comment-command-invalid": (
        "The comment-command input has a line break in it, so no comment can be a comment command"
    ),
    "trigger-events-invalid": (
        "The trigger-events input names something that is not a trigger event, so no review was requested"
    ),
    "owner-authorization-on-a-non-user-repository": (
        "Owner authorization is set on a repository not owned by a user account, so no one can request a review"
    ),
    "unknown-authorization": 'The authorization input is neither "team" nor "owner", so no one can request a review',
}


def finished(value: str) -> dict[str, Any] | None:
    """The decision value parsed, if it is a finished decision (a skip or a fire), or else None."""
    try:
        decision = json.loads(value)
    except ValueError:
        return None
    if isinstance(decision, dict) and decision.get("decision") in ("skip", "fire"):
        return decision
    return None


try:
    output("decision", FAILED)
    value = os.environ.get("SECOND") or os.environ.get("FIRST") or ""
    decision = finished(value)
    if decision is None:
        error("The request decision did not finish; no review was requested")
        value, decision = FAILED, json.loads(FAILED)
    reason = decision.get("reason")
    if isinstance(reason, str) and reason in ERRORS:
        error(ERRORS[reason])
    # Passed on as the decision step wrote it.
    output("decision", value)
    # A Push request is not sent yet: the settle job waits for pushes to settle, then writes the final decision's line.
    waiting = decision.get("decision") == "fire" and decision.get("kind") == "push"
    report_summary(summary(decision, "waiting for pushes to settle" if waiting else "requested"))
except Exception as failure:  # noqa: BLE001 The decision-failed skip, written first, stands.
    error(f"Could not report the request decision ({type(failure).__name__})")

