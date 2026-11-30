"""Atomic finite-wait parking; t_059aaa02's operator contract, not hold detection."""
import argparse
import concurrent.futures
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from hermes_cli import kanban as cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tests.hermes_cli.test_kanban_triage_schedule_contract import board, dump, loop_triage, CASES

DATE = "2026-12-06T09:45:00+01:00"


def revision(conn, tid):
    return conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (tid,)).fetchone()[0]


def park(conn, tid, **overrides):
    from hermes_cli.kanban_scheduling import schedule_triage_task
    args = dict(not_before=DATE, expected_event_id=revision(conn, tid),
                reason="Inspect natural run after the date", evidence_refs=["owner-comment:9515"],
                actor="generalist")
    args.update(overrides)
    return schedule_triage_task(conn, tid, **args)


def rows(conn, table):
    return [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def test_finite_wait_parks_atomically_with_audit_and_no_dispatch(board, monkeypatch):
    from hermes_cli import kanban_db_dispatch as dispatch
    # Real profile eligibility; the spawn callback is the only replaced side effect.
    from hermes_cli.profiles import get_profile_dir
    profile = get_profile_dir("generalist")
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text("{}\n")
    tids = [loop_triage(board, *case) for case in CASES]
    held = tids.pop()
    held_before = kb.get_task(board, held)
    parent = kb.create_task(board, title="Retained completed linkage")
    assert kb.complete_task(board, parent, summary="Prerequisite satisfied")
    kb.link_tasks(board, parent_id=parent, child_id=tids[0])
    for tid, date in zip(tids, [DATE, "2026-12-01T05:45+01:00"]):
        before = dict(board.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())
        preserved = {t: rows(board, t) for t in ("task_runs", "task_links", "task_comments", "task_events")}
        token = revision(board, tid)
        # Pause after the uncommitted UPDATE. A separate real dispatcher tick
        # must not see Ready/Todo; it can only finish after this transaction.
        updated, tick_started = threading.Event(), threading.Event()
        original = kb._append_event
        observations = []
        spawns = []
        def append(conn, task_id, kind, *args, **kwargs):
            if task_id == tid and kind == "scheduled":
                updated.set()
                assert tick_started.wait(10)
            return original(conn, task_id, kind, *args, **kwargs)
        def tick():
            assert updated.wait(10)
            with kbc.connect_closing() as other:
                observations.append(kb.get_task(other, tid).status)
                tick_started.set()
                return dispatch.dispatch_once(other, spawn_fn=lambda *a, **k: spawns.append(a),
                                              reconcile_orphans=False)
        monkeypatch.setattr(kb, "_append_event", append)
        with concurrent.futures.ThreadPoolExecutor() as pool:
            future = pool.submit(tick)
            assert park(board, tid, not_before=date) == (True, None)
            result = future.result(timeout=20)
        monkeypatch.setattr(kb, "_append_event", original)
        assert observations == ["triage"]
        assert not result.skipped_locked
        assert not result.spawned and not spawns
        after = dict(board.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())
        assert after == {**before, "status": "scheduled"}
        for table in ("task_runs", "task_links"):
            assert rows(board, table) == preserved[table]
        assert rows(board, "task_comments")[:-1] == preserved["task_comments"]
        assert rows(board, "task_events")[:-2] == preserved["task_events"]
        event = [e for e in kb.list_events(board, tid) if e.kind == "scheduled"][-1]
        assert event.payload == dict(reason="Inspect natural run after the date", not_before=date,
                                     evidence_refs=["owner-comment:9515"], actor="generalist",
                                     prior_status="triage", expected_event_id=token)
        assert event.run_id is None
        snapshot = dump(board)
        assert park(board, tid, expected_event_id=token)[0] is False
        assert kb.claim_task(board, tid, claimer="duplicate") is None
        assert dump(board) == snapshot
    # No prose classifier: the same needs_input marker describes the held card.
    # The operator does NOT select it. Dispatch cannot release it.
    assert kb.get_task(board, held) == held_before
    assert kb.get_task(board, held).block_kind == kb.get_task(board, tids[0]).block_kind
    # Negative control: this dispatcher really can claim/spawn an eligible card.
    control = kb.create_task(board, title="Dispatch control", assignee="generalist")
    spawns = []
    result = dispatch.dispatch_once(board, spawn_fn=lambda task, *a, **k: spawns.append(task.id),
                                    reconcile_orphans=False)
    assert spawns == [control], result
    assert [entry[0] for entry in result.spawned] == [control]
    assert kb.get_task(board, control).status == "running"


@pytest.mark.parametrize("case", [
    "missing-date", "naive-date", "bad-date", "missing-cas", "stale-cas", "boolean-cas",
    "no-evidence", "no-reason", "worker", "delegate", "review", "ready", "running", "scheduled",
    "bad-offset", "invalid-calendar", "changed-comment", "changed-body", "delegate-context",
])
def test_denial_is_full_database_noop(board, monkeypatch, case):
    tid = loop_triage(board, *CASES[0])
    overrides = {}
    inputs = {
        "missing-date": {"not_before": None}, "naive-date": {"not_before": "2026-12-06T09:45"},
        "bad-date": {"not_before": "after natural run"}, "missing-cas": {"expected_event_id": None},
        "stale-cas": {"expected_event_id": revision(board, tid) - 1},
        "boolean-cas": {"expected_event_id": True}, "no-evidence": {"evidence_refs": []},
        "no-reason": {"reason": " "}, "bad-offset": {"not_before": "2026-12-06T09:45+00:60"},
        "invalid-calendar": {"not_before": "2026-02-30T09:45Z"},
    }
    overrides.update(inputs.get(case, {}))
    if case in {"changed-comment", "changed-body"}:
        overrides["expected_event_id"] = revision(board, tid)
        if case == "changed-comment":
            kb.add_comment(board, tid, "generalist", "new evidence supersedes prior decision")
        else:
            assert kb.edit_task(board, tid, body="Changed obligation")
    if case == "worker":
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    if case == "delegate":
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    if case == "review":
        tid = kb.create_task(board, title="Review analogue", assignee="generalist")
        assert kb.request_review(board, tid, summary="implementation ready", reviewer="gurney")
        for attempt in range(kb.BLOCK_RECURRENCE_LIMIT):
            assert kb.claim_review_task(board, tid, claimer="reviewer")
            assert kb.block_task(board, tid, kind="needs_input", reason="review evidence needed")
            if attempt < kb.BLOCK_RECURRENCE_LIMIT - 1:
                assert kb.unblock_task(board, tid)
        assert kb.get_task(board, tid).status == "triage"
    if case in {"ready", "running", "scheduled"}:
        tid = kb.create_task(board, title="Non-triage", assignee="generalist")
        if case == "running":
            assert kb.claim_task(board, tid, claimer="active-worker")
        if case == "scheduled":
            assert kb.schedule_task(board, tid)
    snapshot = dump(board)
    from agent.delegation_context import delegated_child_context
    with delegated_child_context() if case == "delegate-context" else nullcontext():
        ok, error = park(board, tid, **overrides)
    assert ok is False and error
    assert dump(board) == snapshot


def test_cas_race_has_exactly_one_winner(board):
    tid = loop_triage(board, *CASES[0])
    token = revision(board, tid)
    start = threading.Barrier(2)
    def contender():
        with kbc.connect_closing() as conn:
            start.wait(timeout=10)
            return park(conn, tid, expected_event_id=token)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: contender(), range(2)))
    assert sorted(ok for ok, _ in results) == [False, True]
    assert len([e for e in kb.list_events(board, tid) if e.kind == "scheduled"]) == 1


@pytest.mark.parametrize("action", ["block", "schedule", "unblock"])
def test_comment_and_operation_rollback_together(board, monkeypatch, action):
    tid = kb.create_task(board, title="Comment transaction", assignee="generalist")
    if action == "unblock":
        assert kb.block_task(board, tid, kind="needs_input")
    before = dump(board)
    def broken_comment(conn, *args, **kwargs):
        assert conn.in_transaction
        assert kb.get_task(conn, tid).status == {"block": "blocked", "schedule": "scheduled", "unblock": "ready"}[action]
        raise RuntimeError("comment storage failure")
    monkeypatch.setattr(kb, "add_comment", broken_comment)
    args = argparse.Namespace(task_id=tid, task_ids=[tid], ids=None,
                              reason="audit" if action == "unblock" else ["audit"], kind=None)
    with pytest.raises(RuntimeError, match="comment storage failure"):
        getattr(cli, "_cmd_" + action)(args)
    assert dump(board) == before


@pytest.mark.parametrize("context", ["operator", "worker", "delegate"])
def test_real_cli_parser_and_authority(board, monkeypatch, context):
    tid = loop_triage(board, *CASES[0])
    def process(*args):
        return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *args],
                              cwd=Path(__file__).parents[2], env=os.environ.copy(),
                              text=True, capture_output=True, timeout=30)
    shown_result = process("show", tid, "--json")
    assert shown_result.returncode == 0, shown_result.stderr
    shown = json.loads(shown_result.stdout)
    token = max(event["id"] for event in shown["events"])
    assert token == revision(board, tid)
    if context == "worker":
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    if context == "delegate":
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    before = dump(board)
    result = process("schedule", tid, "inspect natural run", "--not-before", DATE,
                     "--expected-event-id", str(token), "--evidence-ref", "owner-comment:9515")
    if context == "operator":
        assert result.returncode == 0, result.stderr
        assert "Scheduled" in result.stdout
        assert kb.get_task(board, tid).status == "scheduled"
    else:
        assert result.returncode == 1, result.stderr
        assert "Scheduled" not in result.stdout
        assert dump(board) == before


@pytest.mark.parametrize("action", ["block", "unblock"])
def test_denied_comment_wrappers_do_not_write(board, action):
    tid = loop_triage(board, *CASES[2])
    before = dump(board)
    args = argparse.Namespace(task_id=tid, task_ids=[tid], ids=None,
                              reason="audit" if action == "unblock" else ["audit"], kind=None)
    assert getattr(cli, "_cmd_" + action)(args) != 0
    assert dump(board) == before


@pytest.mark.parametrize("fail_at", ["scheduled", "commented"])
def test_parking_audit_failure_rolls_back_everything(board, monkeypatch, fail_at):
    tid = loop_triage(board, *CASES[0])
    before = dump(board)
    append = kb._append_event
    def fail(conn, task_id, kind, *args, **kwargs):
        if kind == fail_at:
            assert kb.get_task(conn, tid).status == "scheduled"
            raise RuntimeError("audit storage failed")
        return append(conn, task_id, kind, *args, **kwargs)
    monkeypatch.setattr(kb, "_append_event", fail)
    with pytest.raises(RuntimeError, match="audit storage failed"):
        park(board, tid)
    assert dump(board) == before


@pytest.mark.parametrize("omission", ["date", "cas", "evidence", "reason", "bulk"])
def test_typed_cli_never_falls_back_or_partially_writes(board, omission):
    tid = loop_triage(board, *CASES[0])
    reason = '"inspect evidence"' if omission != "reason" else ""
    flags = {
        "date": f"--not-before {DATE}", "cas": f"--expected-event-id {revision(board, tid)}",
        "evidence": "--evidence-ref owner:decision",
    }
    flags.pop(omission, None)
    suffix = f" --ids {tid}" if omission == "bulk" else ""
    before = dump(board)
    output = cli.run_slash(f'schedule {tid} {reason} {" ".join(flags.values())}{suffix}')
    assert "Scheduled" not in output, output
    assert dump(board) == before

