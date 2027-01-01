"""Subscription-specific follow-up instructions stay in the internal wake turn."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.kanban_watchers_notifier import _KanbanNotification


def test_subscription_guidance_reaches_wake_without_changing_stock_guidance():
    notification = _KanbanNotification(
        SimpleNamespace(),
        {'sub': {'task_id': 't_demo', 'platform': 'telegram', 'chat_id': 'chat',
                 'delivery_mode': 'wake', 'delivery_metadata': {
                     'wake_guidance': 'Report only the promised result; otherwise return NO_REPLY.'}},
         'task': SimpleNamespace(title='job', assignee='worker', session_id='existing'),
         'events': [SimpleNamespace(kind='completed', payload={}, id=1)], 'board': 'test'},
        platform_cls=Platform, sub_fail_counts={},
    )
    notification.build_wake_text()
    assert 'Report only the promised result; otherwise return NO_REPLY.' in notification.synth
    assert 'automatic task-status notification' in notification.synth
    assert not notification.send_passive


@pytest.mark.asyncio
@pytest.mark.parametrize('admitted', [True, False])
async def test_strict_subscription_uses_pinned_admission_or_retries(tmp_path, admitted):
    from gateway.wake import WakeNotAccepted
    class Adapter:
        pass
    runner = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=False),
        _resolve_profile_home_for_source=lambda source: tmp_path,
        _dispatch_plugin_message_injection=AsyncMock(return_value=admitted),
    )
    sub = {'task_id': 't_demo', 'platform': 'telegram', 'chat_id': 'chat',
           'thread_id': '7', 'user_id': 'sender', 'chat_type': 'dm',
           'notifier_profile': 'requester', 'delivery_mode': 'wake',
           'delivery_metadata': {'existing_session_key': 'existing-route'}}
    notification = _KanbanNotification(runner, {'sub': sub, 'task': None},
                                       platform_cls=Platform, sub_fail_counts={})
    notification.plat = Platform.TELEGRAM
    notification.adapter = Adapter()
    notification.synth = 'internal handoff'
    notification.wake_diagnostic = True
    if admitted:
        await notification.wake()
    else:
        with pytest.raises(WakeNotAccepted):
            await notification.wake()
    args = runner._dispatch_plugin_message_injection.await_args.kwargs
    assert args['session_key'] == 'existing-route'
    assert args['require_receipt'] is True
    assert args['notification_category'] == 'diagnostic'
    assert args['expected_source'] == {
        'platform': Platform.TELEGRAM, 'chat_id': 'chat', 'thread_id': '7',
        'user_id': 'sender', 'user_id_alt': None, 'chat_type': 'dm',
        'profile': 'requester', 'scope_id': None, 'parent_chat_id': None,
    }
    assert runner._dispatch_plugin_message_injection.await_count == 1
