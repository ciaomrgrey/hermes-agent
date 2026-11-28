"""Dashboard restart follows the live owner, not the selected profile's old PID file.

The fixture is a supervised process with real Hermes locks, runtime records and
control socket. Only the OS service-manager discovery is replaced in the CLI
child; profile bootstrap, routing, SIGUSR1, exit wait and fresh-PID verification
are production code. No messaging adapters or external services are started.
"""
import os
import subprocess
import sys
import threading

import pytest
from starlette.testclient import TestClient

OWNER = r'''
import asyncio, os, signal
from pathlib import Path
from gateway import status
from gateway.control_socket import GatewayControlServer
from gateway import host_rendezvous as hr

async def main():
    home = Path(os.environ['HERMES_HOME'])
    assert status.acquire_gateway_runtime_lock()
    status.write_pid_file()
    status.write_runtime_status(gateway_state='running', served_profiles=['default', 'alpha', 'beta'])
    assert hr.publish_record(hr.ROLE_GATEWAY, home=str(home))
    server = GatewayControlServer(home)
    assert await server.start()
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGUSR1, stopped.set)
    print('READY', flush=True)
    await stopped.wait()
    # A bounded in-flight work unit finishes before this owner releases its lock.
    status.write_runtime_status(gateway_state='draining')
    await asyncio.sleep(0.1)
    with (home / 'drained').open('a') as out:
        out.write(str(os.getpid()) + '\n')
    await server.stop()
    status.remove_pid_file()
    status.release_gateway_runtime_lock()
asyncio.run(main())
'''

CLI = r'''
import sys
from pathlib import Path
from hermes_cli import main
main._apply_profile_override()
from hermes_cli import gateway as gw
from types import SimpleNamespace
assert Path(gw.__file__).resolve().is_relative_to(Path.cwd())
# This test's supervisor is a Python thread, never the machine's launchd/systemd.
gw._installed_service_kind_for = lambda *a: None
gw._dispatch_via_service_manager_if_s6 = lambda *a: False
gw._get_restart_exit_wait_budget = lambda: 10.0
def forbidden(*a, **k):
    raise AssertionError('restart must not stop/foreground-run a fixture or live gateway')
gw.stop_profile_gateway = forbidden
gw.run_gateway = forbidden
gw._cmd_restart(SimpleNamespace(system=False, all=False, force=False))
'''


@pytest.fixture
def estate(tmp_path, monkeypatch):
    home = tmp_path / 'estate'
    for name in ('alpha', 'beta', 'solo'):
        profile = home / 'profiles' / name
        profile.mkdir(parents=True)
        (profile / 'config.yaml').write_text('{}\n')
    (home / 'config.yaml').write_text('gateway: {multiplex_profiles: true}\n')
    monkeypatch.setenv('HERMES_HOME', str(home))
    monkeypatch.setenv('HERMES_GATEWAY_LOCK_DIR', str(tmp_path / 'locks'))
    from hermes_constants import get_default_hermes_root
    assert get_default_hermes_root() == home
    from hermes_cli import web_server as ws, web_server_gateway as wg
    from hermes_cli import gateway as gw
    monkeypatch.setattr(ws, '_LAST_GATEWAY_RESTART', None)
    monkeypatch.setattr(ws, 'GATEWAY_RESTART_COOLDOWN_SECONDS', 0)
    monkeypatch.setattr(wg, '_ACTION_LOG_DIR', tmp_path / 'logs')
    for name in ('_ACTION_PROCS', '_ACTION_COMMANDS', '_ACTION_IDS', '_ACTION_RESULTS'):
        monkeypatch.setattr(wg, name, {})
    # The reaper scans the whole OS and is not part of routing a restart.
    monkeypatch.setattr(gw, '_reap_unsupervised_gateway_orphans', lambda: 0)
    real_popen = subprocess.Popen

    def cli_child(cmd, **kwargs):
        assert cmd[:3] == [sys.executable, '-m', 'hermes_cli.main']
        return real_popen([sys.executable, '-c', CLI, *cmd[3:]], **kwargs)

    monkeypatch.setattr(wg, '_dashboard_spawn_executable', lambda: sys.executable)
    monkeypatch.setattr(wg.subprocess, 'Popen', cli_child)
    yield home, ws, wg, real_popen
    for proc in wg._ACTION_PROCS.values():
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.macos_only
@pytest.mark.spawns_gateway_lookalike
@pytest.mark.parametrize('owner_profile', ['default', 'alpha'])
def test_restart_selected_profiles_drains_and_replaces_the_live_host(estate, owner_profile):
    home, ws, wg, popen = estate
    from gateway import host_attach
    client = TestClient(ws.app, headers={ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN})
    owner_home = home if owner_profile == 'default' else home / 'profiles' / owner_profile
    env = {**os.environ, 'HERMES_HOME': str(owner_home)}
    children = []
    stopping = threading.Event()

    launcher = home.parent / 'hermes'
    launcher.write_text('import sys; sys.path.insert(0, ' + repr(str(ws.PROJECT_ROOT)) + ')\n' + OWNER)

    def start():
        child = popen([sys.executable, str(launcher), '-p', owner_profile, 'gateway', 'run', '--external-supervisor'],
                      cwd=ws.PROJECT_ROOT, env=env, stdout=subprocess.PIPE, text=True)
        children.append(child)
        assert child.stdout.readline().strip() == 'READY'
        return child

    first = start()

    def supervise():
        child = first
        while not stopping.is_set():
            child.wait()
            if stopping.is_set():
                return
            child = start()

    thread = threading.Thread(target=supervise, daemon=True)
    thread.start()
    try:
        for selected in ('alpha', 'beta', 'alpha', 'default'):
            host_attach.invalidate_host_gateway_cache()
            old = host_attach.host_gateway_serving(selected)
            assert old is not None and old.home == owner_home
            response = client.post('/api/gateway/restart', params={'profile': selected})
            assert response.status_code == 200, response.text
            proc = wg._ACTION_PROCS['gateway-restart']
            assert proc.wait(timeout=25) == 0, (wg._ACTION_LOG_DIR / 'gateway-restart.log').read_text()
            status = client.get('/api/actions/gateway-restart/status', params={'lines': 30})
            assert status.status_code == 200, status.text
            outcome = status.json()
            assert response.json()['pid'] == outcome['pid']
            assert outcome['exit_code'] == 0 and not outcome['running']
            host_attach.invalidate_host_gateway_cache()
            new = host_attach.host_gateway_serving(selected)
            assert new is not None and new.pid != old.pid and new.home == owner_home
            assert str(old.pid) in (owner_home / 'drained').read_text().splitlines()
        assert wg._gateway_subcommand('solo', 'restart') == ['-p', 'solo', 'gateway', 'restart']
    finally:
        client.close()
        stopping.set()
        for child in children:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=10)
        thread.join(timeout=10)
        host_attach.invalidate_host_gateway_cache()


def test_failed_restart_is_retained_by_the_status_endpoint(estate):
    home, ws, wg, popen = estate
    client = TestClient(ws.app, headers={ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN})
    # Real child failure, not a fabricated status response.
    def refused(cmd, **kwargs):
        return popen([sys.executable, '-c', "print('Restart refused by supervisor'); raise SystemExit(78)"], **kwargs)
    wg.subprocess.Popen = refused
    response = client.post('/api/gateway/restart', params={'profile': 'solo'})
    assert response.status_code == 200, response.text
    wg._ACTION_PROCS['gateway-restart'].wait(timeout=10)
    for _ in range(2):
        reply = client.get('/api/actions/gateway-restart/status', params={'lines': 30})
        assert reply.status_code == 200, reply.text
        status = reply.json()
        assert status['pid'] == response.json()['pid'] and status['exit_code'] == 78
        assert not status['running']
        assert 'Restart refused by supervisor' in status['lines']
    client.close()
