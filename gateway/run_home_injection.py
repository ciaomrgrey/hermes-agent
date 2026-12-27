"""Local, event-driven plugin wake of an existing configured home conversation.

The control socket supplies the same local-user boundary as other control verbs;
profile consent and the restored source's current authorization still apply.
No session creation, mailbox polling, or automatic replay after uncertainty.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging

logger = logging.getLogger(__name__)


def inject_home_message_verb(runner, loop):
    """Return a control-socket handler; success means adapter admission, not a reply."""
    def handler(params=None):
        params = params or {}
        if any(not isinstance(params.get(k), str) or not params[k]
               for k in ('profile', 'platform', 'plugin_id', 'content')):
            return {'status': 'rejected', 'error': 'profile, platform, plugin_id and content required'}
        expected = params.get('expected_source')
        if expected is not None and (not isinstance(expected, dict)
                or set(expected) != {'chat_id', 'user_id', 'chat_type'}
                or any(not isinstance(v, str) or not v for v in expected.values())):
            return {'status': 'rejected', 'error': 'expected_source requires chat_id, user_id and chat_type strings'}
        if len(params['content']) > 16000:
            return {'status': 'rejected', 'error': 'content too large'}
        if loop.is_closed() or not runner._running or runner._draining:
            return {'status': 'rejected', 'error': 'gateway not accepting'}
        # Pipe handlers can run on the loop on Windows. Refuse rather than deadlock
        # or return a scheduling acknowledgement disguised as admission.
        try:
            if asyncio.get_running_loop() is loop:
                return {'status': 'rejected', 'error': 'handler requires control executor'}
        except RuntimeError:
            pass
        future = asyncio.run_coroutine_threadsafe(_inject_home_message(runner, params), loop)
        try:
            return future.result(timeout=10)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return {'status': 'unknown', 'error': 'admission timed out; do not replay'}
        except Exception:
            logger.exception('Home message injection failed')
            return {'status': 'unknown', 'error': 'admission failed; do not replay'}
    return handler


async def _inject_home_message(runner, params):
    from gateway.config import Platform, load_gateway_config
    from gateway.run import _profile_runtime_scope
    from gateway.session import profile_from_session_key_namespace
    from hermes_cli.config import load_config_readonly

    profile = params['profile']
    home = (getattr(runner, '_served_profile_homes', None) or {}).get(profile)
    if home is None:
        return {'status': 'rejected', 'error': 'profile is not served'}
    with _profile_runtime_scope(home):
        cfg = load_config_readonly() or {}
        consent = cfg.get('plugins', {}).get('entries', {}).get(params['plugin_id'], {})
        if consent.get('allow_gateway_injection') is not True or consent.get('enabled') is False:
            return {'status': 'rejected', 'error': 'plugin gateway injection is not permitted'}
        platform = Platform(params['platform'])
        gateway_config = load_gateway_config()
        platform_config = gateway_config.platforms.get(platform)
        if platform_config is None or not platform_config.enabled:
            return {'status': 'rejected', 'error': 'home platform is disabled'}
        target = gateway_config.get_home_channel(platform)
        if target is None:
            return {'status': 'rejected', 'error': 'no configured home channel'}
        entries = await runner.async_session_store.list_sessions()
        # Standalone gateways retain legacy agent:main keys even for named profiles.
        namespace_profile = profile if runner.config.multiplex_profiles else 'default'
        matches = [e for e in entries if e.origin is not None
                   and e.origin.platform == platform
                   and str(e.origin.chat_id) == str(target.chat_id)
                   and (e.origin.thread_id or None) == (target.thread_id or None)
                   and (not target.scope_id or e.origin.scope_id == target.scope_id)
                   and (not target.user_id or e.origin.user_id == target.user_id)
                   and profile_from_session_key_namespace(e.session_key.split(':')[1]) == namespace_profile]
        if len(matches) != 1:
            return {'status': 'rejected', 'error': 'home conversation missing or ambiguous'}
        entry = matches[0]
        accepted = await runner._dispatch_plugin_message_injection(
            session_key=entry.session_key, content=params['content'], plugin_id=params['plugin_id'],
            expected_session_id=entry.session_id, require_receipt=True,
            expected_source=params.get('expected_source'))
        receipt = {'status': 'admitted' if accepted else 'rejected', 'profile': profile,
                   'session_key': entry.session_key, 'session_id': entry.session_id,
                   'platform': platform.value, 'chat_id': str(target.chat_id),
                   'thread_id': target.thread_id}
        if not accepted:
            receipt['error'] = 'existing conversation did not admit the message'
        logger.info('Home message injection receipt: %s', receipt)
        return receipt
