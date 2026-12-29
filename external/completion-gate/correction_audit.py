"""Read-only projection of post-close corrections; never used to permit a reply.

Existing rewrite receipts win. Otherwise the first provable later same-profile
comment/completion wins. This is action evidence, not semantic prose validation.
No migrations, board writes, notifications, or retrospective gate receipts.
"""
from collections import defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3


@contextmanager
def readonly(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def _later_action(db, row):
    params = (row["task_id"], row["profile"], row["created"])
    comment = db.execute("""SELECT id,created_at FROM task_comments
        WHERE task_id=? AND author=? AND created_at>?
        ORDER BY created_at,id LIMIT 1""", params).fetchone()
    choices = []
    if comment:
        choices.append((comment["created_at"], 0, comment["id"], "comment"))
    completion = db.execute("""SELECT e.id,e.created_at FROM task_events e
        JOIN task_runs r ON r.id=e.run_id AND r.task_id=e.task_id
        WHERE e.task_id=? AND r.profile=? AND e.created_at>? AND e.kind='completed'
        ORDER BY e.created_at,e.id LIMIT 1""", params).fetchone()
    if completion:
        choices.append((completion["created_at"], 1, completion["id"], "completion"))
    # An archive run belongs to the reaped worker, NOT necessarily the actor.
    # Only the native explicit actor payload can attribute that action safely.
    for event in db.execute("""SELECT id,created_at,payload FROM task_events
            WHERE task_id=? AND created_at>? AND kind='archived'
            ORDER BY created_at,id""", (row["task_id"], row["created"])):
        try:
            payload = json.loads(event["payload"] or "null")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and payload.get("actor") == row["profile"]:
            choices.append((event["created_at"], 1, event["id"], "completion"))
            break
    return min(choices) if choices else None


def events(path):
    """Backfill an in-memory view from immutable audit bindings + board history.

    Missing board evidence remains uncorrected with lookup='unavailable'. Gate
    journal read/schema errors propagate, rather than producing false zero counts.
    """
    if not Path(path).exists():
        return []
    with readonly(path) as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id")]
        has_audits = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='block_card_audits'").fetchone()
        audits = {r["block_id"]: dict(r) for r in db.execute("SELECT * FROM block_card_audits")} if has_audits else {}
    pending = defaultdict(list)
    for row in rows:
        audit = audits.get(row["id"], {})
        row.update(blocked_after_close=int(audit.get("status_at_block") in {"done", "blocked"}),
                   post_close_corrected_at=audit.get("corrected_at"),
                   post_close_comment_id=audit.get("comment_id"),
                   post_close_correction_kind=None, post_close_correction_id=None,
                   post_close_correction_lookup="not_needed")
        if not row["blocked_after_close"]:
            continue
        if audit.get("corrected_at") is not None:
            row.update(post_close_correction_kind="rewrite",
                       post_close_correction_id=audit.get("correction_event_id"))
        else:
            pending[audit["board_path"]].append(row)
    for board_path, scoped in pending.items():
        try:
            with readonly(board_path) as board:
                for row in scoped:
                    action = _later_action(board, row)
                    row["post_close_correction_lookup"] = "available"
                    if action:
                        at, _, identity, kind = action
                        row.update(post_close_correction_kind=kind,
                                   post_close_correction_id=identity,
                                   post_close_corrected_at=at)
        except (OSError, sqlite3.Error):
            # A partial failed read is not a complete board snapshot.
            for row in scoped:
                row.update(post_close_correction_lookup="unavailable",
                           post_close_correction_kind=None,
                           post_close_correction_id=None, post_close_corrected_at=None)
    return rows
