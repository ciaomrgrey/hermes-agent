"""Synchronous card-only audit, using Kanban's native comment primitive.

The gate journal is an outbox, not a second board. Board-side dedup and insertion
share one write transaction, so a crash between the two DB commits is retryable.
No status transitions, notifications, board migrations, or background workers.
"""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

AUTHOR = "completion-gate"
WARNING = "final reply blocked after close; summary unverified until corrected"
CLOSED = {"done", "blocked"}
logger = logging.getLogger(__name__)


def status_snapshot(path, task_id):
    """Read committed status without first waiting for the board's writer.

    BEGIN IMMEDIATE writers permit this read. If even a read is unavailable,
    retain unknown rather than using a later status as historical evidence.
    """
    from .diagnostics import failure
    try:
        db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        try:
            task = db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            return task[0] if task else "missing"
        finally:
            db.close()
    except Exception as exc:
        logger.warning("Completion gate card status unavailable %s", failure(exc))
        return "unknown"


@contextmanager
def board_connection(path):
    from .gate import DeadlineConnection, _deadline
    # mode=rw must not create a mistaken/default board. Native schema belongs to core.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True,
                         timeout=0, factory=DeadlineConnection)
    db.row_factory = sqlite3.Row
    deadline = _deadline.get()
    if deadline is not None:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def comment_once(db, task, body):
    from hermes_cli.kanban_db import add_comment
    found = db.execute("SELECT id FROM task_comments WHERE task_id=? AND author=? AND body=?",
                       (task, AUTHOR, body)).fetchone()
    if found:
        return found["id"]
    comment_id = add_comment(db, task, AUTHOR, body)
    found = db.execute("SELECT body FROM task_comments WHERE id=?", (comment_id,)).fetchone()
    if found is None or found["body"] != body:
        raise RuntimeError("card_comment_readback_failed")
    return comment_id


def sync(gate, block_id, *, correction_id=None, capture_status=False):
    """Persist at block time; re-fire repairs interrupted writes without duplicates.

    Only the fresh block path may capture status. A retry never reconstructs a
    missing historical binding. The binding never changes, including after reopen.
    Return whether this block still needs an assessed same-turn correction.
    """
    with gate.connect() as db:
        event = db.execute("SELECT * FROM events WHERE id=? AND action='block'", (block_id,)).fetchone()
        audit = db.execute("SELECT * FROM block_card_audits WHERE block_id=?", (block_id,)).fetchone()
    if event is None or os.environ.get("HERMES_KANBAN_TASK") != event["task_id"]:
        return False
    if audit is None:
        if not capture_status:
            return False
        from hermes_cli.kanban_db import kanban_db_path
        path = kanban_db_path().resolve()
        status = status_snapshot(path, event["task_id"])
        # Persist readable block-time evidence BEFORE waiting for any board writer.
        # A timeout leaves a pending closed audit count, not a retry-time guess.
        with gate.connect() as db:
            db.execute("INSERT OR IGNORE INTO block_card_audits (block_id,board_path,status_at_block) VALUES(?,?,?)",
                       (block_id, str(path), status))
            audit = db.execute("SELECT * FROM block_card_audits WHERE block_id=?", (block_id,)).fetchone()
    if audit["status_at_block"] not in CLOSED:
        return False
    with board_connection(Path(audit["board_path"])) as board:
        reasons = list(dict.fromkeys(c["mismatch"] for c in json.loads(event["claims"])
                                     if c.get("verdict") == "failed"))
        # Only existing deterministic mismatch codes, never rejected prose/references.
        body = f"Completion gate block {block_id}\n" + "\n".join(reasons) + "\n" + WARNING
        comment_id = comment_once(board, event["task_id"], body)
        if correction_id is not None and audit["correction_event_id"] is None:
            with gate.connect() as db:
                # The evaluated pass is committed before its follow-up; retry can recover it.
                db.execute("UPDATE block_card_audits SET correction_event_id=? WHERE block_id=? AND correction_event_id IS NULL",
                           (correction_id, block_id))
                audit = db.execute("SELECT * FROM block_card_audits WHERE block_id=?", (block_id,)).fetchone()
        correction_comment_id = None
        if audit["correction_event_id"] is not None:
            correction_comment_id = comment_once(board, event["task_id"],
                                                 f"Completion gate block {block_id}\ncorrected in time")
    # Board commit precedes the receipt. A lost receipt is repaired by exact-body dedup.
    with gate.connect() as db:
        db.execute("UPDATE block_card_audits SET comment_id=? WHERE block_id=?", (comment_id, block_id))
        if correction_comment_id is not None:
            db.execute("""UPDATE block_card_audits SET correction_comment_id=?,
                       corrected_at=COALESCE(corrected_at, (SELECT created FROM events WHERE id=correction_event_id))
                       WHERE block_id=?""", (correction_comment_id, block_id))
    return correction_comment_id is None
