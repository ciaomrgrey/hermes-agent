"""Dashboard mutation-boundary coverage for ``on_kanban_task_updated``.

The dashboard plugin API's priority/title/body editors write task rows with
direct SQL, bypassing every ``kanban_db`` mutator — the exact gap the RFC
#58548 mutation-boundary review called out. These tests verify each
direct-SQL write path (single-task PATCH and bulk POST) reports through
``kanban_db.notify_task_updated`` with the right ``changed_fields``.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.plugins import get_plugin_manager


def _load_plugin_router():
    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    assert plugin_file.exists(), f"plugin file missing: {plugin_file}"
    spec = importlib.util.spec_from_file_location(
        "hermes_dashboard_plugin_kanban_task_updated_test", plugin_file,
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def client(kanban_home):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


@pytest.fixture
def captured_updates():
    mgr = get_plugin_manager()
    events: list[dict] = []
    saved = {k: list(v) for k, v in mgr._hooks.items()}
    mgr._hooks.setdefault("on_kanban_task_updated", []).append(
        lambda **kw: events.append(kw)
    )
    try:
        yield events
    finally:
        mgr._hooks = saved


def _make_task(title="t"):
    conn = kbc.connect()
    try:
        return kb.create_task(conn, title=title, assignee="alice")
    finally:
        conn.close()


@pytest.mark.parametrize("bulk", [False, True])
def test_dashboard_restore_keeps_blocked_without_recurrence(client, bulk):
    status = "unarchive"
    tid = _make_task()
    with kbc.connect() as conn:
        assert kb.block_task(conn, tid, reason="permission hold", kind="needs_input")
        assert kb.archive_task(conn, tid)
        before = kb.get_task(conn, tid)
    if bulk:
        response = client.post("/api/plugins/kanban/tasks/bulk", json={"ids": [tid], "status": status})
        assert response.json()["results"][0]["ok"]
    else:
        response = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"status": status})
    assert response.status_code == 200
    with kbc.connect() as conn:
        after = kb.get_task(conn, tid)
        assert after.status == "blocked"
        assert (after.assignee, after.block_kind, after.block_recurrences) == (
            before.assignee, before.block_kind, before.block_recurrences)
        assert kb.recompute_ready(conn) == 0
        event = [e for e in kb.list_events(conn, tid) if e.kind == "unarchived"][-1]
        assert event.payload["actor"] == "dashboard"
    # Explicit restore on a live card refuses; mixed edits cannot alter ownership.
    response = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"status": "unarchive"})
    assert response.status_code == 409
    with kbc.connect() as conn:
        kb.archive_task(conn, tid)
    response = client.patch(f"/api/plugins/kanban/tasks/{tid}",
                            json={"status": "unarchive", "assignee": "another"})
    assert response.status_code == 409
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "archived"
        assert kb.get_task(conn, tid).assignee == before.assignee


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("status", ["ready", "unarchive"])
def test_restore_replay_never_releases_hold(client, kanban_home, bulk, status):
    from hermes_cli import kanban_db_dispatch as dispatch
    from hermes_cli.profiles import get_profile_dir

    # A real eligible owner makes the subsequent dispatch check discriminating.
    owner_home = get_profile_dir("generalist")
    owner_home.mkdir(parents=True, exist_ok=True)
    (owner_home / "config.yaml").write_text("{}\n")
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="held", assignee="generalist")
        assert kb.block_task(conn, tid, reason="permission hold", kind="needs_input")
        before = kb.get_task(conn, tid)
        assert kb.archive_task(conn, tid)

    def request(action, *, ok):
        if bulk:
            response = client.post("/api/plugins/kanban/tasks/bulk",
                                   json={"ids": [tid], "status": action})
            assert response.status_code == 200
            result = response.json()["results"][0]
            assert result["ok"] is ok
            return result.get("error", "")
        response = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"status": action})
        assert response.status_code == (200 if ok else 409)
        return response.json().get("detail", "")

    spawned = []
    for attempt in range(2):
        error = request(status, ok=status == "unarchive" and attempt == 0)
        if status == "ready":
            assert "reload" in error.lower() and "unarchive" in error
        with kbc.connect() as conn:
            dispatch.dispatch_once(conn, spawn_fn=lambda task, workspace: spawned.append(task.id))
            assert not spawned
            task = kb.get_task(conn, tid)
            assert task.status == ("blocked" if status == "unarchive" else "archived")
            assert (task.assignee, task.block_kind, task.block_recurrences) == (
                before.assignee, before.block_kind, before.block_recurrences)
            events = [e for e in kb.list_events(conn, tid) if e.kind == "unarchived"]
            assert len(events) == (1 if status == "unarchive" else 0)

    if status == "ready":
        request("unarchive", ok=True)
        request("unarchive", ok=False)
    with kbc.connect() as conn:
        assert kb._has_sticky_block(conn, tid)
        dispatch.dispatch_once(conn, spawn_fn=lambda task, workspace: spawned.append(task.id))
        assert not spawned
        task = kb.get_task(conn, tid)
        assert (task.status, task.assignee, task.block_kind, task.block_recurrences) == (
            "blocked", before.assignee, before.block_kind, before.block_recurrences)
        events = [e for e in kb.list_events(conn, tid) if e.kind == "unarchived"]
        assert len(events) == 1
        assert events[0].payload["actor"] == "dashboard"
        assert events[0].payload["reason"] == "Restore from dashboard"

    # A distinct, deliberate unblock still works; the same dispatcher can spawn it.
    request("ready", ok=True)
    with kbc.connect() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        dispatch.dispatch_once(conn, spawn_fn=lambda task, workspace: spawned.append(task.id))
        assert spawned == [tid]


def test_patch_priority_fires_task_updated(client, captured_updates):
    tid = _make_task()
    captured_updates.clear()
    r = client.patch(f"/api/plugins/kanban/tasks/{tid}", json={"priority": 5})
    assert r.status_code == 200
    assert len(captured_updates) == 1
    kw = captured_updates[0]
    assert kw["task_id"] == tid
    assert kw["changed_fields"] == ["priority"]
    assert kw["board"]



def test_bulk_priority_fires_task_updated_per_task(client, captured_updates):
    tid1 = _make_task("a")
    tid2 = _make_task("b")
    captured_updates.clear()
    r = client.post(
        "/api/plugins/kanban/tasks/bulk",
        json={"ids": [tid1, tid2], "priority": 3},
    )
    assert r.status_code == 200
    assert all(entry["ok"] for entry in r.json()["results"])
    fired = {kw["task_id"]: kw for kw in captured_updates}
    assert set(fired) == {tid1, tid2}
    assert all(kw["changed_fields"] == ["priority"] for kw in fired.values())
