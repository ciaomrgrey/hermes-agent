"""Restoration is not promotion: preserve holds, ownership and historical records."""
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as dispatch


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect() as conn:
        yield conn


def make_source(conn, status):
    parent = kb.create_task(conn, title="parent", triage=True) if status == "todo" else None
    tid = kb.create_task(conn, title="held", assignee="generalist", parents=[parent] if parent else [])
    if status == "blocked":
        assert kb.block_task(conn, tid, reason="attended install", kind="needs_input")
    elif status == "review":
        assert kb.request_review(conn, tid, summary="review this", reviewer="gurney")
    assert kb.get_task(conn, tid).status == status
    return tid


def preserved(conn, tid):
    return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} WHERE task_id = ?", (tid,))]
            for table in ("task_runs", "task_comments", "task_attachments")}


@pytest.mark.parametrize("status", ["blocked", "ready", "todo", "review"])
@pytest.mark.parametrize("legacy", [False, True])
def test_roundtrip_preserves_state_history_and_dispatch_hold(conn, status, legacy):
    tid = make_source(conn, status)
    before = kb.get_task(conn, tid)
    kb.add_comment(conn, tid, "gurney", "Keep open per owner")
    kb.add_attachment(conn, tid, filename="evidence.txt", stored_path="evidence.txt",
                      content_type="text/plain", size=1, uploaded_by="gurney")
    assert kb.archive_task(conn, tid, actor="gabriel", reason="mistaken duplicate")
    if legacy:
        # The installed version recorded only actor/reason, not a state snapshot.
        conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'archived'",
                     (json.dumps({"actor": "gabriel", "reason": "mistaken duplicate"}), tid))
        conn.commit()
    kb.add_comment(conn, tid, "generalist", "Restore after release")
    history = preserved(conn, tid)
    assert kb.unarchive_task(conn, tid, actor="generalist", reason="restore hold")
    after = kb.get_task(conn, tid)
    for field in ("status", "assignee", "block_kind", "block_recurrences"):
        assert getattr(after, field) == getattr(before, field)
    assert preserved(conn, tid) == history
    event = [e for e in kb.list_events(conn, tid) if e.kind == "unarchived"][-1]
    assert event.payload["actor"] == "generalist"
    assert event.payload["reason"] == "restore hold"
    assert event.payload["status"] == status
    if status == "blocked":
        assert kb._has_sticky_block(conn, tid)
        spawned = []
        dispatch.dispatch_once(conn, spawn_fn=lambda *a, **kw: spawned.append(a))
        assert not spawned
        assert kb.get_task(conn, tid).status == "blocked"
        assert kb.get_task(conn, tid).block_recurrences == before.block_recurrences
    # Repeated archive/restore must use the latest archive, not an older source.
    assert kb.archive_task(conn, tid)
    assert kb.unarchive_task(conn, tid, actor="generalist", reason="second restore")
    assert kb.get_task(conn, tid).status == status
    with pytest.raises(ValueError, match="not archived"):
        kb.unarchive_task(conn, tid, actor="generalist", reason="duplicate call")


@pytest.mark.parametrize("legacy", [False, True])
def test_restore_reverses_archived_assignment_and_preserves_counter(conn, legacy):
    tid = make_source(conn, "blocked")
    conn.execute("UPDATE tasks SET block_recurrences = 2 WHERE id = ?", (tid,))
    conn.commit()
    kb.assign_task(conn, tid, "owner-before-archive")
    kb.archive_task(conn, tid)
    if legacy:
        conn.execute("UPDATE task_events SET payload = NULL WHERE task_id = ? AND kind = 'archived'", (tid,))
        conn.commit()
    kb.assign_task(conn, tid, "someone-else")
    kb.assign_task(conn, tid, None)
    kb.unarchive_task(conn, tid, actor="owner", reason="restore")
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee, task.block_kind, task.block_recurrences) == (
        "blocked", "owner-before-archive", "needs_input", 2)


def test_snapshot_restore_survives_pruned_block_event_and_regates_children(conn):
    parent = make_source(conn, "blocked")
    child = kb.create_task(conn, title="child", assignee="generalist", parents=[parent])
    kb.archive_task(conn, parent)
    assert kb.get_task(conn, child).status == "ready"
    # Retained snapshot must be enough to restore a sticky hold.
    conn.execute("DELETE FROM task_events WHERE task_id = ? AND kind != 'archived'", (parent,))
    conn.commit()
    kb.unarchive_task(conn, parent, actor="owner", reason="restore hold")
    assert kb.get_task(conn, parent).status == "blocked"
    assert kb.get_task(conn, child).status == "todo"
    assert kb.recompute_ready(conn) == 0
    assert not kb.claim_task(conn, child)


@pytest.mark.parametrize("damage", ["unknown-before", "unknown-after", "invalid-snapshot", "running"])
def test_ambiguous_or_unrestorable_archive_refuses_without_changes(conn, damage):
    tid = make_source(conn, "ready")
    if damage == "running":
        kb.claim_task(conn, tid)
    if damage == "unknown-before":
        kb._append_event(conn, tid, "future_transition", {})
        conn.commit()
    kb.archive_task(conn, tid)
    if damage.startswith("unknown"):
        conn.execute("UPDATE task_events SET payload = NULL WHERE task_id = ? AND kind = 'archived'", (tid,))
    if damage == "unknown-after":
        kb._append_event(conn, tid, "future_transition", {})
    if damage == "invalid-snapshot":
        conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'archived'",
                     (json.dumps({"previous_state": {"status": "ready"}}), tid))
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM task_events WHERE task_id = ?", (tid,))]
    with pytest.raises(ValueError):
        kb.unarchive_task(conn, tid, actor="owner", reason="restore")
    assert kb.get_task(conn, tid).status == "archived"
    assert before == [tuple(row) for row in conn.execute("SELECT * FROM task_events WHERE task_id = ?", (tid,))]


def test_restore_is_atomic_to_observer_and_second_caller_refuses(conn, monkeypatch):
    tid = make_source(conn, "blocked")
    kb.archive_task(conn, tid)
    with kbc.connect() as observer:
        append = kb._append_event
        seen = []

        def observe(c, task_id, kind, *args, **kwargs):
            if kind == "unarchived":
                seen.append(kb.get_task(observer, tid).status)
            return append(c, task_id, kind, *args, **kwargs)

        monkeypatch.setattr(kb, "_append_event", observe)
        kb.unarchive_task(conn, tid, actor="first", reason="restore")
        seen.append(kb.get_task(observer, tid).status)
        with pytest.raises(ValueError, match="not archived"):
            kb.unarchive_task(observer, tid, actor="second", reason="lost race")
        assert seen == ["archived", "blocked"]
        assert len([e for e in kb.list_events(conn, tid) if e.kind == "unarchived"]) == 1


def test_two_concurrent_restorers_commit_one_audit_event(conn):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    tid = make_source(conn, "blocked")
    kb.archive_task(conn, tid)
    barrier = Barrier(2)

    def restore(actor):
        with kbc.connect() as own:
            barrier.wait(timeout=10)
            try:
                return kb.unarchive_task(own, tid, actor=actor, reason="restore")
            except ValueError as exc:
                assert "not archived" in str(exc)
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(restore, ["first", "second"])) == [False, True]
    assert kb.get_task(conn, tid).status == "blocked"
    assert len([e for e in kb.list_events(conn, tid) if e.kind == "unarchived"]) == 1


def test_cli_restore_and_delegated_child_fence(conn, monkeypatch, capsys):
    from hermes_cli import kanban
    from agent import delegation_context

    tid = make_source(conn, "blocked")
    assert kb.archive_task(conn, tid)
    import argparse
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["kanban", "unarchive", tid, "--reason", "restore hold"])
    monkeypatch.setattr(delegation_context, "kanban_path_is_fenced", lambda path: True)
    assert kanban.kanban_command(args) != 0
    assert kb.get_task(conn, tid).status == "archived"
    monkeypatch.setattr(delegation_context, "kanban_path_is_fenced", lambda path: False)
    assert kanban.kanban_command(args) == 0
    assert kb.get_task(conn, tid).status == "blocked"
    assert "Restored" in capsys.readouterr().out
    assert kanban.kanban_command(args) != 0
    with pytest.raises(SystemExit):
        parser.parse_args(["kanban", "unarchive", tid])


def test_cli_process_restores_legacy_review_hold_and_enforces_native_fence(conn, monkeypatch):
    import os
    import subprocess
    import sys
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER

    # Incident shape: review -> claimed -> needs_input -> owner reassignment -> archive.
    tid = make_source(conn, "review")
    assert kb.claim_review_task(conn, tid)
    assert kb.block_task(conn, tid, reason="Keep open per owner", kind="needs_input")
    assert kb.assign_task(conn, tid, "generalist")
    assert kb.archive_task(conn, tid, actor="gabriel", reason="mistaken duplicate")
    conn.execute("UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'archived'",
                 (json.dumps({"actor": "gabriel", "reason": "mistaken duplicate"}), tid))
    conn.commit()
    env = os.environ.copy()
    env.pop("HERMES_KANBAN_TASK", None)
    env.pop("HERMES_KANBAN_RUN_ID", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    cmd = [sys.executable, "-m", "hermes_cli.main", "kanban", "unarchive", tid,
           "--reason", "restore owner hold"]
    env[DELEGATED_CHILD_ENV_MARKER] = str(kb.kanban_home())
    refused = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    assert refused.returncode != 0
    assert "delegate_task child" in refused.stderr
    assert kb.get_task(conn, tid).status == "archived"
    env.pop(DELEGATED_CHILD_ENV_MARKER)
    restored = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    assert restored.returncode == 0, restored.stderr
    assert "-> blocked" in restored.stdout
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind, task.block_recurrences, task.assignee) == (
        "blocked", "needs_input", 1, "generalist")
    assert kb.recompute_ready(conn) == 0


def test_snapshot_cannot_override_restore_actor_or_reason(conn):
    tid = make_source(conn, "blocked")
    kb.archive_task(conn, tid)
    event = conn.execute("SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'archived'",
                         (tid,)).fetchone()
    payload = json.loads(event["payload"])
    payload["previous_state"].update(actor="forged", reason="forged", archive_event_id=-1)
    conn.execute("UPDATE task_events SET payload = ? WHERE id = ?", (json.dumps(payload), event["id"]))
    conn.commit()
    kb.unarchive_task(conn, tid, actor="real-owner", reason="actual reason")
    restored = [e for e in kb.list_events(conn, tid) if e.kind == "unarchived"][-1]
    assert restored.payload["actor"] == "real-owner"
    assert restored.payload["reason"] == "actual reason"
    assert restored.payload["archive_event_id"] == event["id"]


def test_restore_is_atomic_and_refuses_missing_history(conn, monkeypatch):
    tid = make_source(conn, "blocked")
    assert kb.archive_task(conn, tid)
    real_append = kb._append_event

    def fail_event(c, task_id, kind, *args, **kwargs):
        if kind == "unarchived":
            raise RuntimeError("audit unavailable")
        return real_append(c, task_id, kind, *args, **kwargs)

    monkeypatch.setattr(kb, "_append_event", fail_event)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        kb.unarchive_task(conn, tid, actor="owner", reason="restore")
    assert kb.get_task(conn, tid).status == "archived"
    monkeypatch.setattr(kb, "_append_event", real_append)
    conn.execute("DELETE FROM task_events WHERE task_id = ?", (tid,))
    conn.commit()
    with pytest.raises(ValueError, match="history"):
        kb.unarchive_task(conn, tid, actor="owner", reason="restore")
    assert kb.get_task(conn, tid).status == "archived"
