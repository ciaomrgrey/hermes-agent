"""Subscription registration preserves an explicit filing event boundary."""
import pytest
from functools import partial

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn


@pytest.fixture
def board(tmp_path):
    conn = kbc.connect(tmp_path / 'boundary.db')
    try:
        yield conn
    finally:
        conn.close()


def test_explicit_boundary_is_insert_only_and_default_still_skips_history(board):
    conn = board
    boundary = conn.execute('SELECT COALESCE(MAX(id), 0) FROM task_events').fetchone()[0]
    tid = kb.create_task(conn, title='Immediate block', assignee='worker', initial_status='blocked')
    last = max(e.id for e in kb.list_events(conn, tid))
    subscribe = partial(kbn.add_notify_sub, conn, task_id=tid, platform='telegram', chat_id='fixture', delivery_mode='wake')
    subscribe(after_event_id=boundary)
    assert kbn.list_notify_subs(conn, tid)[0]['last_event_id'] == boundary
    # Resubscription must neither skip pending events nor replay consumed ones.
    subscribe(after_event_id=last)
    assert kbn.list_notify_subs(conn, tid)[0]['last_event_id'] == boundary
    conn.execute('UPDATE kanban_notify_subs SET last_event_id = ? WHERE task_id = ?', (last, tid))
    conn.commit()
    subscribe(after_event_id=boundary)
    assert kbn.list_notify_subs(conn, tid)[0]['last_event_id'] == last
    kbn.add_notify_sub(conn, task_id=tid, platform='telegram', chat_id='ordinary')
    default = next(s for s in kbn.list_notify_subs(conn, tid) if s['chat_id'] == 'ordinary')
    assert default['last_event_id'] == last
    assert default['delivery_mode'] == 'notify'


@pytest.mark.parametrize('invalid', [-1, True, '0', 1.5])
def test_invalid_boundary_never_registers(board, invalid):
    tid = kb.create_task(board, title='Boundary validation', assignee='worker')
    with pytest.raises(ValueError, match='non-negative integer'):
        kbn.add_notify_sub(board, task_id=tid, platform='telegram', chat_id='fixture', after_event_id=invalid)
    assert not kbn.list_notify_subs(board, tid)
