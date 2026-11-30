"""Operator-only finite-wait parking, without releasing Triage to dispatch."""
from __future__ import annotations

from datetime import datetime
import os
import re
import sqlite3

from agent.delegation_context import is_delegated_child_process_context
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


# Require an explicit ISO calendar date, clock time and UTC offset (or Z).
_NOT_BEFORE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)


def schedule_triage_task(
    conn: sqlite3.Connection, task_id: str, *, not_before: str | None,
    expected_event_id: int | None, reason: str | None, evidence_refs: list[str] | None, actor: str,
) -> tuple[bool, str | None]:
    """Park the exact reviewed revision in one transaction; never synthesize a run.

    Authority is the orchestrator's decision, NOT an inferred classification of
    prose/holds. A future natural run is evidence to inspect, not acceptance.
    Scheduled has no automatic wake and unblock does not enforce this date.
    """
    if os.environ.get("HERMES_KANBAN_TASK") or is_delegated_child_process_context():
        return False, "triage scheduling is orchestrator-only (no workers or delegate children)"
    if not isinstance(not_before, str) or not _NOT_BEFORE.fullmatch(not_before):
        return False, "not_before must be a timezone-qualified ISO-8601 date and time"
    try:
        parsed = datetime.fromisoformat(not_before.replace("Z", "+00:00"))
        if parsed.utcoffset() is None:
            return False, "not_before requires a timezone"
    except ValueError:
        return False, "not_before is not a valid ISO-8601 date and time"
    if type(expected_event_id) is not int or expected_event_id <= 0:
        return False, "expected_event_id must be a positive integer"
    if not isinstance(reason, str) or not reason.strip():
        return False, "reason is required"
    if not isinstance(actor, str) or not actor.strip():
        return False, "actor is required"
    if (not isinstance(evidence_refs, list) or not evidence_refs
            or any(not isinstance(ref, str) or not ref.strip() for ref in evidence_refs)):
        return False, "at least one nonblank evidence reference is required"

    with kbc.write_txn(conn):
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None or row["status"] != "triage":
            return False, "task must be in triage"
        # Refuse even a dangling claim rather than recovering/closing its run.
        if any(row[key] is not None for key in ("current_run_id", "claim_lock", "worker_pid")):
            return False, "task has an outstanding claim or run"
        if kb._resume_status_from_events(conn, task_id) == "review":
            return False, "review-derived phase cannot be parked in scheduled"
        current = conn.execute(
            "SELECT MAX(id) FROM task_events WHERE task_id = ?", (task_id,),
        ).fetchone()[0]
        if current != expected_event_id:
            return False, "stale expected_event_id; re-read the task and evidence"
        conn.execute("UPDATE tasks SET status = 'scheduled' WHERE id = ?", (task_id,))
        kb._append_event(conn, task_id, "scheduled", {
            "reason": reason, "not_before": not_before, "evidence_refs": evidence_refs,
            "actor": actor, "prior_status": "triage", "expected_event_id": expected_event_id,
        })
        kb.add_comment(conn, task_id, actor, f"SCHEDULED: {reason}")
    return True, None


def cmd_schedule_triage(args) -> int:
    """Typed flags select the strict single-card path, never a stock fallback."""
    from hermes_cli import kanban as cli

    if getattr(args, "ids", None):
        return cli._err("triage scheduling requires one task and its exact event ID")
    with kbc.connect_closing() as conn:
        ok, error = schedule_triage_task(
            conn, args.task_id, not_before=getattr(args, "not_before", None),
            expected_event_id=getattr(args, "expected_event_id", None),
            reason=cli._joined_words(args.reason),
            evidence_refs=getattr(args, "evidence_refs", None), actor=cli._profile_author(),
        )
    return cli._ok_or_err(ok, f"cannot schedule {args.task_id}: {error}",
                          f"Scheduled {args.task_id} (operator unblock required)")
