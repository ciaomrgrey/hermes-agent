"""Local IPC must wake the existing home conversation, never create a parallel lane."""
import asyncio


import pytest
import yaml

from evals.heartbeat_idle_wire import WireAdapter
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.control_socket import GatewayControlServer, query_gateway_control
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore


@pytest.mark.asyncio
async def test_home_injection_real_socket_existing_route_profile_scope(tmp_path, monkeypatch):
    from gateway.run_home_injection import inject_home_message_verb

    runner = object.__new__(GatewayRunner)
    runner._running, runner._draining = True, False
    runner._running_agents = {}
    runner._primary_profile_name = 'alpha'
    runner._served_profile_homes = {}
    runner._profile_adapters = {}
    runner._background_tasks = set()
    runner._is_user_authorized_for_source = lambda *a, **kw: True
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner.session_store = SessionStore(tmp_path / 'sessions', runner.config)
    entries, adapters, received = {}, {}, []
    for profile in ('alpha', 'beta'):
        home = tmp_path / profile
        home.mkdir()
        (home / 'config.yaml').write_text(yaml.safe_dump({
            'platforms': {'telegram': {'enabled': True, 'home_channel': {'platform': 'telegram', 'chat_id': '42'}}},
            'plugins': {'entries': {'test-wake': {'allow_gateway_injection': True}}},
        }))
        runner._served_profile_homes[profile] = home
        adapter = WireAdapter(PlatformConfig(enabled=True, typing_indicator=False), Platform.TELEGRAM)
        adapter.wire = []
        adapters[profile] = adapter
        source = SessionSource(platform=Platform.TELEGRAM, chat_id='42', user_id='42', chat_type='dm', profile=profile)
        entries[profile] = runner.session_store.get_or_create_session(source)
        async def handler(event):
            received.append((event.source.profile, event.metadata, event.allow_gateway_control))
            return 'same-thread reply'
        adapter.set_message_handler(handler)
        adapter.set_busy_session_handler(runner._handle_active_session_busy_message)
        await adapter.connect()
    runner._delivery_adapter_for = lambda source: adapters.get(source.profile)
    server = GatewayControlServer(tmp_path, verb_handlers={
        'inject-home-message': inject_home_message_verb(runner, asyncio.get_running_loop())})
    assert await server.start()
    try:
        for profile in ('alpha', 'beta', 'alpha'):
            receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
                'profile': profile, 'platform': 'telegram', 'plugin_id': 'test-wake', 'content': '/approve always',
                'expected_source': {'chat_id': '42', 'user_id': '42', 'chat_type': 'dm'}}, timeout=15)
            assert receipt['status'] == 'admitted', receipt
            assert receipt['session_id'] == entries[profile].session_id
            for adapter in adapters.values():
                while adapter._background_tasks:
                    await asyncio.gather(*list(adapter._background_tasks))
        assert [r[0] for r in received] == ['alpha', 'beta', 'alpha']
        for profile, metadata, control in received:
            assert metadata['gateway_session_id'] == entries[profile].session_id
            assert metadata['gateway_session_strict'] is True
            assert control is False
        assert len(runner.session_store.list_sessions()) == 2
        assert len(adapters['alpha'].wire) == 2 and len(adapters['beta'].wire) == 1
        # Admission is not inferred from a no-op handler returning None.
        adapters['beta'].set_message_handler(None)
        receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
            'profile': 'beta', 'platform': 'telegram', 'plugin_id': 'test-wake', 'content': 'PASS'}, timeout=15)
        assert receipt['status'] == 'rejected'
        # Missing / disabled / unserved / ambiguous routes never create a lane.
        for profile, plugin in [('missing', 'test-wake'), ('alpha', 'not-consented')]:
            receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
                'profile': profile, 'platform': 'telegram', 'plugin_id': plugin, 'content': 'PASS'}, timeout=15)
            assert receipt['status'] == 'rejected'
        assert len(received) == 3
        # A configured home and authorized user do not establish caller intent.
        for key, value in [('chat_id', '99'), ('user_id', '99'), ('chat_type', 'group')]:
            expected = {'chat_id': '42', 'user_id': '42', 'chat_type': 'dm', key: value}
            receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
                'profile': 'alpha', 'platform': 'telegram', 'plugin_id': 'test-wake', 'content': 'PASS',
                'expected_source': expected}, timeout=15)
            assert receipt['status'] == 'rejected'
        assert len(received) == 3
        runner._is_user_authorized_for_source = lambda *a, **kw: False
        receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
            'profile': 'alpha', 'platform': 'telegram', 'plugin_id': 'test-wake', 'content': 'PASS'}, timeout=15)
        assert receipt['status'] == 'rejected'
        runner._is_user_authorized_for_source = lambda *a, **kw: True
        # A route selected before /new must not be silently redirected to its replacement.
        assert not await runner._dispatch_plugin_message_injection(
            session_key=entries['alpha'].session_key, content='stale', plugin_id='test-wake',
            expected_session_id='previous-session', require_receipt=True)
        # Two different conversation lanes at one home destination are ambiguous.
        runner.session_store.get_or_create_session(SessionSource(platform=Platform.TELEGRAM,
            chat_id='42', user_id='other-user', chat_type='group', profile='alpha'))
        receipt = await asyncio.to_thread(query_gateway_control, tmp_path, 'inject-home-message', params={
            'profile': 'alpha', 'platform': 'telegram', 'plugin_id': 'test-wake', 'content': 'PASS'}, timeout=15)
        assert receipt['status'] == 'rejected' and 'ambiguous' in receipt['error']
        assert len(received) == 3
    finally:
        await server.stop()
        for adapter in adapters.values():
            await adapter.disconnect()


@pytest.mark.parametrize('expected', [{}, {'chat_id': '42'}, '42',
    {'chat_id': 42, 'user_id': '42', 'chat_type': 'dm'},
    {'chat_id': '42', 'user_id': '', 'chat_type': 'dm'},
    {'chat_id': '42', 'user_id': '42', 'chat_type': 'dm', 'extra': 'ignored'}])
def test_invalid_source_constraints_fail_before_scheduling(expected):
    from gateway.run_home_injection import inject_home_message_verb
    # No usable runner/loop: malformed constraints cannot get as far as scheduling.
    handler = inject_home_message_verb(None, None)
    receipt = handler({'profile': 'alpha', 'platform': 'telegram', 'plugin_id': 'test-wake',
                       'content': 'PASS', 'expected_source': expected})
    assert receipt['status'] == 'rejected'
    assert 'expected_source' in receipt['error']
