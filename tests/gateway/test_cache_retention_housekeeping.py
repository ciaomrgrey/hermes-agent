"""The hourly tick reaches each served home's caches without restarting it."""
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import gateway.run as gateway_run


class Ticks(threading.Event):
    def __init__(self, count):
        super().__init__()
        self.remaining = count

    def is_set(self):
        return self.remaining <= 0

    def wait(self, timeout=None):
        self.remaining -= 1
        return True


@pytest.fixture
def homes(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    a = fake_home / ".hermes"
    b = a / "profiles" / "b"
    for home in (a, b):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("model:\n  provider: nous\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("HERMES_HOME", str(a))
    # Run the real scheduler and real cache chores, not unrelated network/DB chores.
    real_chore = gateway_run._housekeeping_chore
    labels = {"Media cache cleanup", "Scratch and spillover cleanup",
              "Spillover cache cleanup", "Scratch cache cleanup"}
    monkeypatch.setattr(gateway_run, "_housekeeping_chore",
                        lambda label, fn, *args, **kw: real_chore(label, fn, *args, **kw)
                        if label in labels else None)
    return a, b


def old(path):
    stamp = time.time() - 48 * 3600
    os.utime(path, (stamp, stamp), follow_symlinks=False)
    return path


@pytest.mark.parametrize("multiplex", [False, True])
@pytest.mark.parametrize("cache", ["spillover", "scratch"])
def test_hourly_retention_visits_only_served_homes_repeatedly(homes, multiplex, cache):
    from agent.secret_scope import set_multiplex_active
    from hermes_constants import get_hermes_home

    a, b = homes
    for home in homes:
        root = home / "cache" / cache
        root.mkdir(parents=True)
        (root / "fresh.txt").write_text("keep")
        if cache == "scratch":
            active = root / "active-tree"
            active.mkdir()
            (active / "recent-child").write_text("keep even with old directory mtime")
            old(active)
            (root / ".last_prune").touch()
            old(root / ".last_prune")
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=multiplex))
    set_multiplex_active(multiplex)
    try:
        # A second tick in the same process must not inherit a one-shot prune latch.
        for cycle in range(2):
            for home in homes:
                stale = home / "cache" / cache / f"stale-{cycle}.txt"
                stale.write_text("expired")
                old(stale)
            gateway_run._start_gateway_housekeeping(Ticks(60), interval=0, runner=runner)
            for home in homes:
                root = home / "cache" / cache
                served = home == a or multiplex
                assert (root / f"stale-{cycle}.txt").exists() is not served
                assert (root / "fresh.txt").read_text() == "keep"
                if cache == "scratch":
                    assert (root / "active-tree" / "recent-child").is_file()
                    assert (root / ".last_prune").is_file()
            assert get_hermes_home() == a
    finally:
        set_multiplex_active(False)
