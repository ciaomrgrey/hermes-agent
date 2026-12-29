"""Archive restoration; old archives are recoverable only with retained evidence."""
from __future__ import annotations

import json
import sqlite3

# Only these events are known not to change lifecycle state. Unknown events
# stop legacy recovery rather than silently skipping a future transition.
_NEUTRAL_EVENTS = frozenset({
    "commented", "attached", "attachment_removed", "assigned", "edited",
    "reprioritized", "heartbeat", "spawned", "model_override", "reasoning_effort",
    "archive_worker_termination",
})
_LEGACY_STATUSES = {
    "blocked": "blocked", "dependency_wait": "todo", "block_loop_detected": "triage",
    "review_requested": "review", "completed": "done", "claimed": "running",
    "scheduled": "scheduled", "specified": "todo", "promoted_manual": "ready",
}
_FIELDS = ("status", "block_kind", "block_recurrences", "assignee")


def _event_payload(event):
    try:
        payload = json.loads(event["payload"] or "{}")
    except (TypeError, ValueError) as exc:
        raise ValueError("archive history contains invalid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("archive history contains a non-object payload")
    return payload


def _legacy_state(conn, task_id, archive, current):
    """Archive itself preserves these row fields. Undo later audited assignments;
    refuse any other post-archive transition and any unknown source event."""
    state = {key: current[key] for key in _FIELDS}
    later = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND id > ? ORDER BY id DESC",
        (task_id, archive["id"]),
    )
    for event in later:
        payload = _event_payload(event)
        if event["kind"] == "assigned" and "from" in payload:
            state["assignee"] = payload["from"]
        elif event["kind"] not in _NEUTRAL_EVENTS - {"assigned"}:
            raise ValueError("archive history cannot establish the pre-archive state")
    earlier = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND id < ? ORDER BY id DESC",
        (task_id, archive["id"]),
    )
    for event in earlier:
        kind = event["kind"]
        if kind in _NEUTRAL_EVENTS:
            continue
        payload = _event_payload(event)
        if kind in ("created", "status", "unarchived"):
            status = payload.get("status")
        elif kind == "promoted":
            status = payload.get("status", "ready")
        else:
            status = _LEGACY_STATUSES.get(kind)
        if status:
            state["status"] = status
            return state
        break
    raise ValueError("archive history cannot establish the pre-archive status")


def unarchive_task(conn: sqlite3.Connection, task_id: str, *, actor: str, reason: str) -> bool:
    """Restore an archived card atomically, never via Ready or a new block.

    Old archives without a snapshot use retained lifecycle history. Missing or
    ambiguous evidence refuses without writes. A terminated running claim cannot
    be resurrected: that source refuses too. Restoring a nonterminal parent uses
    the existing descendant-invalidation policy, not a new dependency bypass.
    """
    from hermes_cli import kanban_db as kb

    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor is required")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason is required")
    terminations = []
    with kb.write_txn(conn):
        current = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if current is None or current["status"] != "archived":
            raise ValueError(f"{task_id} is not archived (or does not exist)")
        archive = conn.execute(
            "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'archived' "
            "ORDER BY id DESC LIMIT 1", (task_id,),
        ).fetchone()
        if archive is None:
            raise ValueError("archive history is missing; cannot restore safely")
        payload = _event_payload(archive)
        state = (payload["previous_state"] if "previous_state" in payload
                 else _legacy_state(conn, task_id, archive, current))
        if not isinstance(state, dict) or not all(key in state for key in _FIELDS):
            raise ValueError("archive history contains an incomplete state snapshot")
        state = {key: state[key] for key in _FIELDS}
        status = state["status"]
        if not isinstance(status, str) or status not in kb.VALID_STATUSES - {"archived", "running"}:
            raise ValueError("archive history has an unrestorable status; terminated runs cannot be resurrected")
        if state["block_kind"] is not None and (
            not isinstance(state["block_kind"], str) or state["block_kind"] not in kb.VALID_BLOCK_KINDS
        ):
            raise ValueError("archive history contains an invalid block kind")
        if type(state["block_recurrences"]) is not int or state["block_recurrences"] < 0:
            raise ValueError("archive history contains invalid block recurrences")
        if state["assignee"] is not None and not isinstance(state["assignee"], str):
            raise ValueError("archive history contains an invalid assignee")
        conn.execute(
            "UPDATE tasks SET status = ?, block_kind = ?, block_recurrences = ?, assignee = ? "
            "WHERE id = ? AND status = 'archived'",
            (*(state[key] for key in _FIELDS), task_id),
        )
        kb._append_event(conn, task_id, "unarchived", {
            "actor": actor, "reason": reason, "archive_event_id": archive["id"], **state,
        })
        if status != "done":
            terminations = kb.invalidate_descendants_for_parent_reopen(
                conn, task_id, author=actor)["terminations"]
    for pid, lock, started in terminations:
        kb._terminate_reclaimed_worker(pid, lock, started_at=started)
    return True
