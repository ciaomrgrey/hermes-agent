"""t_89755e11: a current needs_input escalation resolves a cited obligation.

The fixture preserves the surviving 23345 rewrite and pre-23344 lifecycle
results. The original blocked 23344 draft is unavailable, not reconstructed.
All boards below are isolated SQLite fixtures, never the live estate board.
"""
from contextlib import contextmanager
import json
import sys
from pathlib import Path
import sqlite3
import time

import pytest

from tests.completion_gate_support import install, module, no_directive


FIXTURE = json.loads((Path(__file__).parent / "fixtures/inaction_block_23344.json").read_text())
DEPENDENCY = "t_28f741ba"


def board_at(path, status="blocked", kind="needs_input"):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, status TEXT, block_kind TEXT)")
        db.executemany("INSERT INTO tasks VALUES(?,?,?)", FIXTURE["board_rows"])
        db.execute("UPDATE tasks SET status=?, block_kind=? WHERE id=?", (status, kind, DEPENDENCY))
    return path


@pytest.mark.parametrize("case,expected", [
    ("needs_input", True), ("ready", False), ("running", False), ("todo", False),
    ("done", False), ("capability", False), ("dependency", False), ("transient", False),
    ("no_kind", False), ("missing_card", False), ("missing_db", False),
    ("corrupt_db", False), ("missing_column", False), ("locked", False),
    ("denied", False), ("unconfigured", False), ("unrelated", False),
    ("no_cards", False), ("user_cards", True), ("in_turn", True),
])
def test_board_evidence_is_exact_current_readonly_and_fails_closed(tmp_path, monkeypatch, case, expected):
    receipts = module("receipts")
    path = board_at(tmp_path / "board ?#.db")
    response, messages, user = FIXTURE["response"], FIXTURE["messages"], ""
    holder = None
    if case in {"ready", "running", "todo", "done"}:
        with sqlite3.connect(path) as db:
            db.execute("UPDATE tasks SET status=? WHERE id=?", (case, DEPENDENCY))
    elif case in {"capability", "dependency", "transient", "no_kind"}:
        with sqlite3.connect(path) as db:
            db.execute("UPDATE tasks SET block_kind=? WHERE id=?", (None if case == "no_kind" else case, DEPENDENCY))
    elif case in {"missing_card", "unrelated"}:
        with sqlite3.connect(path) as db:
            db.execute("DELETE FROM tasks WHERE id=?", (DEPENDENCY,))
            if case == "unrelated":
                db.execute("INSERT INTO tasks VALUES('t_11111111', 'blocked', 'needs_input')")
    elif case in {"missing_db", "in_turn"}:
        path = tmp_path / "absent.db"
        if case == "in_turn":
            messages = messages + [{"role": "tool", "tool_name": "kanban_comment",
                                    "content": {"ok": True, "task_id": DEPENDENCY}}]
    elif case == "corrupt_db":
        path.write_bytes(b"not a SQLite database")
    elif case == "missing_column":
        with sqlite3.connect(path) as db:
            db.execute("ALTER TABLE tasks RENAME COLUMN block_kind TO old_kind")
    elif case == "locked":
        holder = sqlite3.connect(path, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
    elif case == "unconfigured":
        path = ""
    elif case == "no_cards":
        response = "I cannot proceed without approval."
    elif case == "user_cards":
        response, user = "I cannot proceed without approval.", "Work " + DEPENDENCY

    connect = sqlite3.connect
    opened = []

    def checked_connect(database, **kwargs):
        if case in {"in_turn", "no_cards"}:
            pytest.fail("resolved/no-card branch must not read the board")
        assert database.endswith("?mode=ro") and kwargs["uri"] is True
        assert 0 <= kwargs["timeout"] <= 1
        opened.append(database)
        if case == "denied":
            raise PermissionError("fixture access denied")
        db = connect(database, **kwargs)
        if case not in {"locked", "corrupt_db"}:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.execute("CREATE TABLE forbidden(value)")
        return db

    monkeypatch.setattr(receipts.sqlite3, "connect", checked_connect)

    started = time.monotonic()
    try:
        result = receipts.assess_inaction(response, messages, user_message=user, kanban_db_path=str(path))
    finally:
        if holder:
            holder.execute("ROLLBACK")
            holder.close()
    assert time.monotonic() - started < 3
    assert (result is None) is expected
    if not expected:
        assert result["mismatch"] == "uncarded_commitment:unsupported_inaction"
    if case == "needs_input":
        assert len(opened) == 1
    if case in {"missing_db", "in_turn"}:
        assert not Path(path).exists()


@pytest.mark.parametrize("status,kind,blocked", [
    ("blocked", "needs_input", False), ("ready", "needs_input", True),
    ("blocked", "capability", True), ("unreadable", "needs_input", True),
])
def test_incident_through_native_hook_reads_board_now_and_preserves_retry(tmp_path, monkeypatch, status, kind, blocked):
    from hermes_cli import plugins

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # Avoid any task-bound audit against the operator's real board.
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    board = board_at(tmp_path / "board.db", status, kind)
    if status == "unreadable":
        board.unlink()
    settings = {"enabled": True, "inaction_enabled": True,
                "db_path": str(tmp_path / "gate.db"), "kanban_db_path": str(board)}
    (tmp_path / "config.yaml").write_text(json.dumps({"plugins": {
        "enabled": ["completion-gate"], "entries": {"completion-gate": {"settings": settings}}}}))
    install(tmp_path)
    manager = plugins.PluginManager()
    manager.discover_and_load()
    plugin = manager._plugins["completion-gate"].module
    assert plugin is not None
    monkeypatch.setattr(plugin, "bounded_extract", lambda *a, **k: [])
    monkeypatch.setattr(plugin, "send", lambda *a, **k: pytest.fail("no transport"))

    def invoke(turn, **kwargs):
        return manager.invoke_hook("before_turn_end", final_response=FIXTURE["response"],
                                   messages=FIXTURE["messages"], user_message="work t_8345635e",
                                   session_id="fixture", turn_id=turn, **kwargs)

    result = invoke("first")
    assert no_directive(result) is not blocked
    events = plugin.Gate(settings, extract=lambda _: []).events()
    assert events[-1]["action"] == ("block" if blocked else "deliver")
    if blocked:
        assert events[-1]["claims"][0]["subtype"] == "unsupported_inaction"
        # Existing one-repair allowance remains distinct from board resolution.
        assert no_directive(invoke("first", already_blocked=True))
        events = plugin.Gate(settings, extract=lambda _: []).events()
        assert events[-1]["action"] == "reentrant_pass"
        assert events[-1]["claims"] == []  # Existing fast reentrant path, no reassessment.
    else:
        # Same plugin, fresh assessments: no cached historical exemption.
        with sqlite3.connect(board) as db:
            db.execute("UPDATE tasks SET status='ready' WHERE id=?", (DEPENDENCY,))
        assert not no_directive(invoke("second"))
        with sqlite3.connect(board) as db:
            db.execute("UPDATE tasks SET status='blocked' WHERE id=?", (DEPENDENCY,))
        assert no_directive(invoke("third"))


@pytest.mark.parametrize("case,blocked", [
    ("atomic_swap", True), ("one_ready", True), ("both_escalated", False),
])
def test_native_hook_requires_one_consistent_board_snapshot(tmp_path, monkeypatch, case, blocked):
    from hermes_cli import plugins

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    board = board_at(tmp_path / "board.db")
    cards = ("t_8345635e", DEPENDENCY)
    with sqlite3.connect(board) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE tasks SET status='blocked', block_kind='needs_input'")
        if case != "both_escalated":
            writer.execute("UPDATE tasks SET status='ready' WHERE id=?", (DEPENDENCY,))
    settings = {"enabled": True, "inaction_enabled": True,
                "db_path": str(tmp_path / "gate.db"), "kanban_db_path": str(board)}
    (tmp_path / "config.yaml").write_text(json.dumps({"plugins": {
        "enabled": ["completion-gate"], "entries": {"completion-gate": {"settings": settings}}}}))
    install(tmp_path)
    manager = plugins.PluginManager()
    manager.discover_and_load()
    plugin = manager._plugins["completion-gate"].module
    assert plugin is not None
    receipts = sys.modules[plugin.__name__ + ".receipts"]
    monkeypatch.setattr(plugin, "bounded_extract", lambda *a, **k: [])
    monkeypatch.setattr(plugin, "send", lambda *a, **k: pytest.fail("no transport"))
    open_readonly = receipts._open_readonly
    observed = []
    closed = []

    class InterleavedReader:
        def __init__(self, db):
            self.db = db
            self.reads = 0

        def execute(self, sql, parameters=()):
            if sql.startswith("SELECT"):
                self.reads += 1
                with sqlite3.connect(board) as writer:
                    if self.reads == 1 and case != "both_escalated":
                        # Arrange whichever ID the set visits first as escalated.
                        # BEGIN is deferred: the reader has not read any row yet.
                        writer.execute("UPDATE tasks SET status=CASE WHEN id=? "
                                       "THEN 'blocked' ELSE 'ready' END", parameters)
                    elif self.reads == 2 and case == "atomic_swap":
                        # One atomic commit; never a state with both escalated.
                        writer.execute("UPDATE tasks SET status=CASE status "
                                       "WHEN 'blocked' THEN 'ready' ELSE 'blocked' END")
                    writer.commit()
                    observed.append(dict(writer.execute("SELECT id, status FROM tasks")))
            return self.db.execute(sql, parameters)

    @contextmanager
    def interleaved_readonly(path):
        with open_readonly(path) as db:
            yield InterleavedReader(db)
        # Verify cleanup on the hook's worker thread, which owns the connection.
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("SELECT 1")
        closed.append(True)

    monkeypatch.setattr(receipts, "_open_readonly", interleaved_readonly)
    result = manager.invoke_hook(
        "before_turn_end", final_response="I cannot proceed without approval. " + " ".join(cards),
        messages=[], user_message="", session_id="snapshot", turn_id="first")
    assert len(observed) == 2  # The writer really ran between the two reads.
    expected_escalated = 2 if case == "both_escalated" else 1
    assert all(list(state.values()).count("blocked") == expected_escalated for state in observed)
    if case == "atomic_swap":
        assert all(observed[0][card] != observed[1][card] for card in cards)
    assert closed == [True]
    assert no_directive(result) is not blocked
    events = plugin.Gate(settings, extract=lambda _: []).events()
    assert events[-1]["action"] == ("block" if blocked else "deliver")
    if blocked:
        assert events[-1]["claims"][0]["subtype"] == "unsupported_inaction"
