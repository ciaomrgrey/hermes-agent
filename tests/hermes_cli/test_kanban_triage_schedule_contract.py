"""t_059aaa02 prerequisite probes, NOT a release candidate.

Native lifecycle analogues of the two finite waits and release-held countercase.
No production cards or databases are opened. CLI no-mutation cases are intended
REDs on the base; a reason string must never authorize releasing Triage.
"""
import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban as cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


CASES = [
    ("t_24f9946f", "GATE not-before=2026-12-06T09:45:00+01:00; inspect natural run"),
    ("t_1f865f3f", "GATE not-before=2026-12-01T05:45:00+01:00; inspect removal evidence"),
    ("t_40036d04", "Lars release hold; do not activate until Lars authorizes release"),
]


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / "isolated-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


def loop_triage(conn, source_id, reason):
    tid = kb.create_task(conn, title=f"Offline analogue {source_id}",
                         body=reason, assignee="generalist", created_by="generalist")
    for attempt in range(kb.BLOCK_RECURRENCE_LIMIT):
        assert kb.claim_task(conn, tid, claimer="fixture") is not None
        # This is precisely why no_open_parent cannot establish date-only
        # eligibility: it records the same classification for human obligations.
        assert kb.block_task(conn, tid, reason=reason, kind="dependency")
        if attempt < kb.BLOCK_RECURRENCE_LIMIT - 1:
            assert kb.unblock_task(conn, tid)
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("triage", "needs_input")
    event = [e for e in kb.list_events(conn, tid) if e.kind == "block_loop_detected"][-1]
    assert event.payload["requested_kind"] == "dependency"
    assert event.payload["rekind_reason"] == "no_open_parent"
    assert task.current_run_id is None
    kb.add_comment(conn, tid, "generalist", reason)
    return tid


def dump(conn):
    return "\n".join(conn.iterdump())


@pytest.mark.parametrize("source_id,reason", CASES, ids=[c[0] for c in CASES])
def test_stock_triage_schedule_refusal_is_atomic(board, source_id, reason):
    tid = loop_triage(board, source_id, reason)
    before = dump(board)
    assert kb.schedule_task(board, tid, reason=reason) is False
    assert kb.claim_task(board, tid, claimer="competing-dispatcher") is None
    assert dump(board) == before
    print(f"{source_id}: native schedule denied; full DB unchanged; no claim")


@pytest.mark.parametrize("source_id,reason", CASES, ids=[c[0] for c in CASES])
def test_denied_cli_schedule_must_not_mutate(board, source_id, reason, capsys):
    tid = loop_triage(board, source_id, reason)
    before = dump(board)
    rc = cli._cmd_schedule(argparse.Namespace(task_id=tid, ids=None, reason=[reason]))
    assert rc != 0
    assert "cannot schedule" in capsys.readouterr().err
    assert kb.get_task(board, tid).status == "triage"
    assert dump(board) == before, "denied schedule committed a misleading SCHEDULED comment/event"
