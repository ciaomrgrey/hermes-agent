"""Pre-mutation evidence retention contract, including the reported Plutus payload."""
import copy
import json
from pathlib import Path

import pytest

from tests.completion_gate_support import install


# t_8cfb397c run 4785: full persisted summary/metadata from kanban_show.
# Task identity is intentionally omitted so replay cannot target the real card.
REPLAY = json.loads((Path(__file__).parent / "fixtures/t_8cfb397c_completion.json").read_text())
TOOLS = ["kanban_complete", "kanban_request_review"]


def load_manager(home, monkeypatch):
    from hermes_cli import plugins
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Deterministic retention validation is independent of optional LLM claim checking.
    (home / "config.yaml").write_text(json.dumps({"plugins": {
        "enabled": ["completion-gate"],
        "entries": {"completion-gate": {"settings": {"enabled": False}}},
    }}))
    install(home)
    manager = plugins.PluginManager()
    manager.discover_and_load()
    assert manager._plugins["completion-gate"].error is None
    return manager


@pytest.fixture
def manager(tmp_path, monkeypatch):
    return load_manager(tmp_path, monkeypatch)


def invoke(manager, tool, args):
    before = copy.deepcopy(args)
    results = manager.invoke_hook("pre_tool_call", tool_name=tool, args=args)
    assert args == before, "validation must not rewrite the handoff"
    return next((r for r in results if isinstance(r, dict) and r.get("action") == "block"), None)


@pytest.mark.parametrize("tool", TOOLS)
def test_reported_completion_rejected(manager, tool):
    block = invoke(manager, tool, REPLAY)
    assert block is not None
    for repair in ("metadata", "kanban_attach", "artifacts", "attachment", "profile-local"):
        assert repair in block["message"]


@pytest.mark.parametrize("tool", TOOLS)
def test_attachment_id_correction_passes(manager, tool):
    args = copy.deepcopy(REPLAY)
    args["metadata"]["evidence_files"] = "attachment 4402: t_8cfb397c-live-evidence.tgz"
    assert invoke(manager, tool, args) is None


@pytest.mark.parametrize("tool", TOOLS)
def test_artifacts_only_workspace_path_passes(manager, tool):
    args = {"summary": "Evidence attached", "artifacts": [REPLAY["metadata"]["evidence_files"]]}
    assert invoke(manager, tool, args) is None


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("field", ["summary", "result", "metadata"])
@pytest.mark.parametrize("path", [
    "workspaces/t_deadbeef/report.txt", "./workspaces/t_deadbeef/report.txt",
    "../workspaces/t_deadbeef/report.txt", "`workspaces/t_deadbeef/report.txt`",
    "/kanban/boards/another-board/workspaces/not-a-task-id/report.txt",
    "~/hermes/kanban/boards/default/workspaces/t_deadbeef/report.txt",
    "file:///Users/test/kanban/boards/estate/workspaces/t_deadbeef/report.txt",
])
def test_all_handoff_fields_and_boards(manager, tool, field, path):
    value = {"nested": [None, 12, {"evidence": path}]} if field == "metadata" else "Evidence: " + path
    assert invoke(manager, tool, {field: value}) is not None


def test_dictionary_keys_are_citations_too(manager):
    assert invoke(manager, TOOLS[0], {"metadata": {"workspaces/t_deadbeef/proof": "pass"}})


def test_nested_artifacts_is_not_an_exemption(manager):
    assert invoke(manager, TOOLS[0], {"metadata": {"artifacts": ["workspaces/t_deadbeef/proof"]}})


def test_artifacts_does_not_excuse_stale_summary(manager):
    path = "workspaces/t_deadbeef/proof"
    assert invoke(manager, TOOLS[0], {"summary": path, "artifacts": [path]})


@pytest.mark.parametrize("value", [
    "attachment 4402", "/home/kanban/boards/estate/attachments/t_deadbeef/proof.txt",
    "/home/profiles/plutus/reports/proof.txt", "workspaces/project/proof.txt",
    "myworkspaces/t_deadbeef/proof.txt", "kanban/boards/estate/workspaces-archive/proof.txt",
    "workspaces/t_", "No evidence paths", "", None,
])
def test_nonmatching_values_pass(manager, value):
    assert invoke(manager, TOOLS[0], {"summary": value, "metadata": {"value": value}}) is None


@pytest.mark.parametrize("tool", ["kanban_comment", "kanban_attach", "kanban_show", "write_file"])
def test_unrelated_tools_unchanged(manager, tool):
    assert invoke(manager, tool, REPLAY) is None


def test_shared_package_a_b_a_profiles(tmp_path, monkeypatch):
    managers = [load_manager(tmp_path / name, monkeypatch) for name in ("a", "b")]
    for manager in (managers[0], managers[1], managers[0]):
        assert invoke(manager, TOOLS[0], REPLAY)


@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("repair", ["attachment", "artifacts"])
def test_native_dispatch_blocks_before_real_board_transition(tmp_path, monkeypatch, tool, repair):
    """No handler mock: rejected call leaves the real isolated card running, correction closes it."""
    from hermes_cli import plugins, kanban_db as kb, kanban_db_connect as kbc
    from model_tools import handle_function_call
    from tools import kanban_tools  # register native tools
    from tools.registry import invalidate_check_fn_cache

    manager = load_manager(tmp_path, monkeypatch)
    monkeypatch.setattr(plugins, "get_plugin_manager", lambda: manager)
    monkeypatch.setenv("HERMES_PROFILE", "test-worker")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    kb.init_db()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="retention regression", assignee="test-worker")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    invalidate_check_fn_cache()
    rejected = json.loads(handle_function_call(tool, copy.deepcopy(REPLAY)))
    assert "kanban_attach" in rejected["error"]
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task is not None and task.status == "running"
    corrected = copy.deepcopy(REPLAY)
    corrected["metadata"]["evidence_files"] = "attachment 4402"
    if repair == "artifacts":
        from hermes_cli import kanban_db_workspace as kbw
        with kbc.connect() as conn:
            task = kb.get_task(conn, tid)
            assert task is not None
            ws = kbw.resolve_workspace(task)
            kbw.set_workspace_path(conn, tid, ws)
        artifact = ws / "proof.txt"
        artifact.write_text("retained evidence\n")
        corrected["metadata"].pop("evidence_files")
        corrected["artifacts"] = [str(artifact)]
    accepted = json.loads(handle_function_call(tool, corrected))
    assert accepted.get("ok") is True, accepted
    if repair == "artifacts":
        readback = json.loads(kanban_tools._handle_attachments({"task_id": tid}))
        attachments = readback["attachments"]
        assert len(attachments) == 1
        assert Path(attachments[0]["stored_path"]).read_text() == "retained evidence\n"
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task is not None and task.status == ("done" if tool == "kanban_complete" else "review")
