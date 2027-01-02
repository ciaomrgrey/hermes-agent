"""A requester task and its delivery owner are one visible commit."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn

TARGET: dict[str, Any] = dict(platform='telegram', chat_id='fixture', notifier_profile='requester', delivery_mode='wake')


def test_task_visibility_subscription_failure_and_nested_rollback(tmp_path, monkeypatch):
    path = tmp_path / 'atomic.db'
    with kbc.connect(path) as conn, kbc.connect(path) as observer:
        real = kbn.add_initial_notify_sub
        entered, proceed = Event(), Event()
        def paused(conn, tid, target):
            # Same connection sees the row, independent reader cannot see/claim it.
            assert kb.get_task(conn, tid)
            entered.set()
            assert proceed.wait(10)
            real(conn, tid, target)
        monkeypatch.setattr(kbn, 'add_initial_notify_sub', paused)
        def create():
            with kbc.connect(path) as writer:
                return kb.create_task(writer, title='atomic', created_by='requester',
                                      initial_status='blocked', initial_notify_sub=TARGET)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(create)
            try:
                assert entered.wait(10)
                assert observer.execute('SELECT count(*) FROM tasks').fetchone()[0] == 0
                assert not kbn.list_notify_subs(observer)
            finally:
                proceed.set()
            tid = future.result(timeout=10)
        sub, = kbn.list_notify_subs(observer, tid)
        assert sub['delivery_mode'] == 'wake'
        assert all(e.id > sub['last_event_id'] for e in kb.list_events(observer, tid))
        baseline = list(conn.iterdump())
        def fail_after_insert(conn, tid, target):
            real(conn, tid, target)
            raise RuntimeError('registration failed after insert')
        monkeypatch.setattr(kbn, 'add_initial_notify_sub', fail_after_insert)
        with pytest.raises(RuntimeError, match='registration failed'):
            kb.create_task(conn, title='must roll back', created_by='requester', initial_notify_sub=TARGET)
        assert list(conn.iterdump()) == baseline
        monkeypatch.setattr(kbn, 'add_initial_notify_sub', real)
        with pytest.raises(RuntimeError, match='outer rollback'):
            with kb.write_txn(conn):
                kb.create_task(conn, title='nested', created_by='requester', initial_notify_sub=TARGET)
                raise RuntimeError('outer rollback')
        assert list(conn.iterdump()) == baseline


def test_refiling_preserves_policy_and_history_and_serializes_concurrent_creates(tmp_path):
    path = tmp_path / 'refile.db'
    with kbc.connect(path) as conn:
        args: dict[str, Any] = dict(title='root', created_by='requester', idempotency_key='root')
        tid = kb.create_task(conn, **args)
        child = kb.create_task(conn, title='release', creator_task_id=tid)
        kb.complete_task(conn, tid, summary='PASS', fire_lifecycle_hook=False)
        kb.complete_task(conn, child, summary='SHIPPED', fire_lifecycle_hook=False)
        assert kb.create_task(conn, **args, initial_notify_sub=TARGET) == tid
        for card in (tid, child):
            sub, = kbn.list_notify_subs(conn, card)
            assert all(e.id <= sub['last_event_id'] for e in kb.list_events(conn, card))
        # Explicit policy and other-seat conflicts survive without cursor rewinds.
        kbn.add_notify_sub(conn, task_id=tid, **{**TARGET, 'delivery_mode': 'notify'})
        before = kbn.list_notify_subs(conn)
        assert kb.create_task(conn, **args, initial_notify_sub=TARGET) == tid
        assert kb.create_task(conn, **args, initial_notify_sub={**TARGET, 'notifier_profile': 'other'}) == tid
        assert kbn.list_notify_subs(conn) == before
    start = Event()
    def create_same():
        with kbc.connect(path) as writer:
            assert start.wait(10)
            return kb.create_task(writer, title='concurrent', created_by='requester',
                                  idempotency_key='concurrent', initial_notify_sub=TARGET)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(create_same) for _ in range(2)]
        start.set()
        ids = [f.result(timeout=10) for f in futures]
    assert ids[0] == ids[1]
    with kbc.connect(path) as observer:
        assert len(kbn.list_notify_subs(observer, ids[0])) == 1
        assert [e.kind for e in kb.list_events(observer, ids[0])] == ['created']
