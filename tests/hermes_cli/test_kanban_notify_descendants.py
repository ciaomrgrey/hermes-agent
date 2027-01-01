"""Late subscriptions and worker creation serialize on the native board lock."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn


@pytest.fixture
def board(tmp_path):
    path = tmp_path / 'descendants.db'
    conn = kbc.connect(path)
    try:
        yield conn, path
    finally:
        conn.close()


def subscribe(conn, tid, **kwargs):
    kbn.add_notify_sub(conn, task_id=tid, platform='telegram', chat_id='fixture',
                       notifier_profile='requester', delivery_mode='wake',
                       delivery_metadata={'existing_session_key': 'fixture-session'}, **kwargs)


def test_catchup_crosses_creator_dependency_and_decomposition_edges(board):
    conn, _ = board
    root = kb.create_task(conn, title='root', assignee='worker')
    creator = kb.create_task(conn, title='creator', assignee='worker', creator_task_id=root)
    linked = kb.create_task(conn, title='linked', assignee='worker', parents=(creator,))
    triage = kb.create_task(conn, title='triage', assignee='worker', creator_task_id=linked, triage=True)
    from hermes_cli.kanban_db_graph import decompose_triage_task
    decomposed = decompose_triage_task(conn, triage, root_assignee='worker',
                                         children=[{'title': 'leaf', 'assignee': 'worker'}])
    assert decomposed
    unrelated = kb.create_task(conn, title='unrelated', assignee='worker')
    for tid in [root, creator, linked, triage, *decomposed]:
        kb._append_event(conn, tid, 'crashed', {'reason': 'fixture'})
    # Normal registration retains its existing, non-propagating contract.
    subscribe(conn, root)
    assert not kbn.list_notify_subs(conn, creator)
    root_row = kbn.list_notify_subs(conn, root)[0]
    subscribe(conn, root, after_event_id=0, include_descendants=True)
    assert kbn.list_notify_subs(conn, root)[0] == root_row
    for tid in [creator, linked, triage, *decomposed]:
        sub = kbn.list_notify_subs(conn, tid)[0]
        assert sub['delivery_mode'] == 'wake'
        assert sub['notifier_profile'] == 'requester'
        assert sub['delivery_metadata'] == root_row['delivery_metadata']
        _, _, events = kbn.claim_unseen_events_for_sub(conn, task_id=tid, platform='telegram',
                                                     chat_id='fixture', kinds=['crashed'])
        assert [e.kind for e in events] == ['crashed']
    assert not kbn.list_notify_subs(conn, unrelated)
    consumed = kbn.list_notify_subs(conn)
    subscribe(conn, root, after_event_id=0, include_descendants=True)
    assert kbn.list_notify_subs(conn) == consumed


def test_default_boundary_does_not_replay_old_descendant_events(board):
    conn, _ = board
    root = kb.create_task(conn, title='root', assignee='worker')
    child = kb.create_task(conn, title='child', assignee='worker', creator_task_id=root,
                           initial_status='blocked')
    subscribe(conn, root, include_descendants=True)
    _, events = kbn.unseen_events_for_sub(conn, task_id=child, platform='telegram', chat_id='fixture')
    assert not events


def test_existing_policies_and_other_root_audiences_are_untouched(board):
    conn, _ = board
    root = kb.create_task(conn, title='root', assignee='worker')
    child = kb.create_task(conn, title='child', assignee='worker', creator_task_id=root)
    kbn.add_notify_sub(conn, task_id=root, platform='telegram', chat_id='other', delivery_mode='notify')
    kbn.add_notify_sub(conn, task_id=child, platform='telegram', chat_id='fixture',
                       notifier_profile='another-seat', delivery_mode='notify',
                       delivery_metadata={'existing_session_key': 'other-session'})
    before = kbn.list_notify_subs(conn, child)
    subscribe(conn, root, after_event_id=0, include_descendants=True)
    assert kbn.list_notify_subs(conn, child) == before


def test_failed_catchup_rolls_back_root_too(board, monkeypatch):
    conn, _ = board
    root = kb.create_task(conn, title='root', assignee='worker')
    def fail(*args):
        raise RuntimeError('fixture insertion failure')
    monkeypatch.setattr(kbn, '_inherit_existing_notify_descendants', fail)
    with pytest.raises(RuntimeError, match='fixture insertion failure'):
        subscribe(conn, root, include_descendants=True)
    assert not kbn.list_notify_subs(conn, root)


def test_creation_attempt_during_catchup_inherits_after_commit(board, monkeypatch):
    conn, path = board
    root = kb.create_task(conn, title='root', assignee='worker')
    # Establish the other connection before the registration writer lock.
    ready, start, attempted = threading.Event(), threading.Event(), threading.Event()
    def create_concurrently():
        with kbc.connect(path) as worker:
            ready.set()
            assert start.wait(5)
            attempted.set()
            return kb.create_task(worker, title='concurrent child', assignee='worker', creator_task_id=root)
    original = kbn._inherit_existing_notify_descendants
    def paused_catchup(connection, key, boundary):
        assert connection.in_transaction
        start.set()
        assert attempted.wait(5)
        assert not future.done()
        original(connection, key, boundary)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(create_concurrently)
        assert ready.wait(5)
        monkeypatch.setattr(kbn, '_inherit_existing_notify_descendants', paused_catchup)
        try:
            subscribe(conn, root, after_event_id=0, include_descendants=True)
        finally:
            start.set()
        child = future.result(timeout=5)
    assert len(kbn.list_notify_subs(conn, child)) == 1
    kb._append_event(conn, child, 'crashed', {'reason': 'fixture'})
    for expected in [['crashed'], []]:
        _, _, events = kbn.claim_unseen_events_for_sub(conn, task_id=child, platform='telegram',
                                                     chat_id='fixture', kinds=['crashed'])
        assert [e.kind for e in events] == expected


def test_new_blocked_child_keeps_initial_stop_after_registration(board):
    conn, _ = board
    root = kb.create_task(conn, title='root', assignee='worker')
    subscribe(conn, root, after_event_id=0, include_descendants=True)
    child = kb.create_task(conn, title='blocked child', assignee='worker', creator_task_id=root,
                           initial_status='blocked')
    _, _, events = kbn.claim_unseen_events_for_sub(conn, task_id=child, platform='telegram',
                                                 chat_id='fixture', kinds=['blocked'])
    assert [e.kind for e in events] == ['blocked']
