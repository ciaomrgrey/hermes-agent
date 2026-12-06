"""Cross-profile restart allowance regression (t_bdd7153d).

A host ticks every profile; a secondary weekly run must not inherit the
host's 30-minute fallback or the schedule of a same-named host job.
"""

import json
import time

import pytest

from cron import jobs, scheduler as sched
from cron.scheduler_provider import _profile_cron_scope


@pytest.fixture(autouse=True)
def isolated_inflight(monkeypatch):
    for name in (
        "_running_job_ids", "_running_since", "_running_allowance_s",
        "_running_futures", "_running_fire_owners", "_running_worker_pids",
        "_inflight_home_paths", "_cron_interval_cache", "_forced_releases",
    ):
        monkeypatch.setattr(sched, name, type(getattr(sched, name))())
    monkeypatch.setattr(sched, "_forced_release_count", 0)


def write_jobs(home, rows):
    cron_dir = home / "cron"
    cron_dir.mkdir(parents=True, exist_ok=True)
    (cron_dir / "jobs.json").write_text(json.dumps({"jobs": rows}))


def register(home, job_ids, age_seconds):
    with _profile_cron_scope(home):
        for job_id in job_ids:
            assert sched.try_register_running_job(job_id)
            sched._running_since[sched._inflight_key(job_id)] = time.time() - age_seconds


def test_weekly_allowance_follows_claim_home_and_sweep_scope(tmp_path, monkeypatch):
    host, secondary = tmp_path / "Host", tmp_path / "Secondary"
    short = {"kind": "interval", "minutes": 5}
    weekly = {"kind": "cron", "expr": "0 9 * * 0"}
    write_jobs(host, [{"id": "shared", "schedule": short},
                      {"id": "short", "schedule": short}])
    write_jobs(secondary, [{"id": job_id, "schedule": weekly}
                           for job_id in ("shared", "weekly-two")])
    register(host, ["short"], 31 * 60)
    register(secondary, ["shared", "weekly-two"], 31 * 60)

    loads = []
    real_load = jobs.load_jobs

    def observed_load():
        loads.append(jobs._current_cron_store().jobs_file)
        return real_load()

    monkeypatch.setattr(jobs, "load_jobs", observed_load)
    for home in (host, secondary, host):
        with _profile_cron_scope(home):
            assert sched.get_wedged_job_ids() == frozenset({"short"})
            assert jobs._current_cron_store().jobs_file == home / "cron" / "jobs.json"
            assert sched._get_hermes_home() == home
    # Both secondary jobs share one parse; repeated drain polls reuse the cache.
    assert sorted(loads) == sorted([home / "cron" / "jobs.json" for home in (host, secondary)])

    with _profile_cron_scope(host):
        sched._sweep_stale_inflight_for_tick([])
        assert not sched.is_job_running("short", home=host)
        assert sched.is_job_running("shared", home=secondary)
    with _profile_cron_scope(secondary):
        sched._sweep_stale_inflight_for_tick([])
        assert sched.is_job_running("shared")

    past_two_weeks = 2 * 7 * 24 * 60 * 60 + 60
    for job_id in ("shared", "weekly-two"):
        sched._running_since[sched._inflight_key(job_id, secondary)] = time.time() - past_two_weeks
    with _profile_cron_scope(host):
        assert sched.get_wedged_job_ids() == frozenset({"shared", "weekly-two"})
        sched._sweep_stale_inflight_for_tick([])
        assert sched.is_job_running("shared", home=secondary)
    with _profile_cron_scope(secondary):
        sched._sweep_stale_inflight_for_tick([])
        assert not sched.get_running_job_ids()
        assert not sched._running_allowance_s
    # Forced-release bookkeeping belongs to the claim's store, never the host decoy.
    with jobs.use_cron_store(host):
        host_job = jobs.get_job("shared")
        assert host_job is not None and host_job.get("last_status") is None
    with jobs.use_cron_store(secondary):
        secondary_job = jobs.get_job("shared")
        assert secondary_job is not None and secondary_job["last_status"] == "error"


@pytest.mark.parametrize("store", ["missing", "corrupt"])
def test_unavailable_claim_store_uses_floor_not_host_schedule(tmp_path, store):
    host, secondary = tmp_path / "Host", tmp_path / "Secondary"
    write_jobs(host, [{"id": "shared", "schedule": {"kind": "cron", "expr": "0 9 * * 0"}}])
    secondary.mkdir()
    if store == "corrupt":
        (secondary / "cron").mkdir()
        (secondary / "cron" / "jobs.json").write_text("not json")
    register(secondary, ["shared"], 29 * 60)
    with _profile_cron_scope(host):
        assert not sched.get_wedged_job_ids()
        sched._running_since[sched._inflight_key("shared", secondary)] = time.time() - 31 * 60
        assert sched.get_wedged_job_ids() == frozenset({"shared"})
        assert jobs._current_cron_store().jobs_file == host / "cron" / "jobs.json"
