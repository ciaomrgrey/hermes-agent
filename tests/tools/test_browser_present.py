"""Human handoffs raise only the explicitly selected local browser page."""
import json
import subprocess

import pytest


def test_present_requires_verified_window_pid_and_tab(monkeypatch):
    from tools import browser_present as p

    calls = []
    state = {"windowState": "fullscreen", "left": -2000, "top": 0, "width": 900, "height": 600}
    focused = {"pid": 42, "visible": True}

    def cdp(method, **kw):
        calls.append((method, kw))
        if method == "SystemInfo.getProcessInfo":
            return {"processInfo": [{"type": "browser", "id": 42}]}
        if method == "Browser.getWindowForTarget":
            return {"windowId": 7, "bounds": dict(state)}
        if method == "Browser.getWindowBounds":
            return {"bounds": dict(state)}
        if method == "Browser.setWindowBounds":
            state.update(kw["bounds"])
        if method == "Target.getTargets":
            return {"targetInfos": [{"type": "page", "targetId": "target", "url": "https://example.test/login"}]}
        if method == "Target.attachToTarget":
            return {"sessionId": "attached"}
        if method == "Runtime.evaluate":
            return {"result": {"value": focused["visible"]}}
        return {}

    monkeypatch.setattr(p, "_mac_state", lambda pid=None: {"frontmost_pid": focused["pid"], "browser_pid": 42,
        "screen": {"left": 0, "top": 25, "width": 1440, "height": 875}})
    monkeypatch.setattr(p, "_activate", lambda pid: None)
    result = p.present(cdp, "target")
    assert result["success"] and result["frontmost_pid"] == 42
    assert result["bounds"]["windowState"] == "normal"
    assert result["bounds"]["left"] >= 0 and result["bounds"]["top"] >= 25
    assert result["active_target_id"] == "target"
    normal = next(i for i, (m, k) in enumerate(calls) if m == "Browser.setWindowBounds" and k["bounds"] == {"windowState": "normal"})
    geometry = next(i for i, (m, k) in enumerate(calls) if m == "Browser.setWindowBounds" and "width" in k["bounds"])
    assert normal < geometry
    for key, value in (("pid", 99), ("visible", False)):
        focused.update(pid=42, visible=True)
        focused[key] = value
        with pytest.raises(p.PresentationError):
            p.present(cdp, "target", timeout=0)
    with pytest.raises(p.PresentationError):
        p.present(cdp, "missing")
    assert not p.local_endpoint("wss://remote.test/devtools/browser/a")
    assert not p.local_endpoint("ws://127.0.0.1:9222@evil.test/a")
    assert not p.local_endpoint("ws://127.0.0.1:9222/a?token=private")


def test_browser_exec_and_vault_only_present_at_handoff(monkeypatch, tmp_path):
    from tools import browser_use_cli as b, browser_present as p, browser_vault_tool as v

    shown = []
    monkeypatch.setattr(p, "present_supervised", lambda tid: shown.append(tid) or {"success": True})
    monkeypatch.setattr(v, "_focus_bound_origin", lambda *a: "https://example.test")
    monkeypatch.setattr(v, "_current_page_origin", lambda *a: "https://example.test")
    from agent.vault_backends import unlock
    monkeypatch.setattr(unlock, "get_save_login_prompt_callback", lambda: None)
    monkeypatch.setattr(unlock, "can_prompt_here", lambda: False)
    result = json.loads(v.browser_vault_save_login(task_id="task"))
    assert result["error_type"] == "prompt_unavailable"
    assert result["presentation"]["success"] and shown == ["task"]

    from types import SimpleNamespace
    from agent import vault_backends, vault_login_classifier as classifier
    locked = SimpleNamespace(name="bitwarden", display_name="Bitwarden", needs_unlock=True, is_unlocked=lambda: False)
    monkeypatch.setattr(vault_backends, "enabled_backends", lambda: [locked])
    monkeypatch.setattr(vault_backends, "backend_for_handle", lambda handle: locked)
    result = json.loads(v.browser_vault_fill("bw:test", task_id="locked-task"))
    assert result["error_type"] == "unlock_unavailable" and shown[-1] == "locked-task"

    # A saved TOTP is automated: never foreground the browser just because it
    # contains authentication controls. Only the human-needed branch raises.
    monkeypatch.setattr(vault_backends, "backend_for_handle", lambda handle: SimpleNamespace(name="local", resolve_otp=lambda h: "fixture-code"))
    monkeypatch.setattr(v, "_eval_js", lambda *a: {"success": True, "result": []})
    monkeypatch.setattr(v, "_eval_js_secret", lambda *a: {"success": True, "result": {"filled": 1}})
    monkeypatch.setattr(classifier, "classify_otp_controls", lambda rows: [object()])
    monkeypatch.setattr(classifier, "build_otp_fills", lambda *a: [])
    before = list(shown)
    assert json.loads(v.browser_vault_enter_code("saved", task_id="automatic"))["success"]
    assert shown == before
    monkeypatch.setattr(classifier, "classify_otp_controls", lambda rows: [])
    result = json.loads(v.browser_vault_enter_code(task_id="passkey"))
    assert result["error_type"] == "no_code_field" and shown[-1] == "passkey"

    monkeypatch.setattr(b, "_find_cli", lambda: ["fake"])
    monkeypatch.setattr(b, "_base_subprocess_env", lambda: {"BU_CDP_URL": "http://127.0.0.1:9222"})
    monkeypatch.setattr(b, "_route_backend", lambda *a: None)
    monkeypatch.setattr(b, "_attach_vault_supervisor", lambda *a: None)
    monkeypatch.setattr(b, "_workspace_dir", lambda *a: str(tmp_path))
    monkeypatch.setattr(b, "_blocked_url_in_code", lambda *a: None)
    monkeypatch.setattr(b, "_read_browser_cfg", lambda: {})
    def run(cmd, code, env, timeout):
        assert "def present(" in code
        # Merely defining the helper must not raise the window.
        return subprocess.CompletedProcess(cmd, 0, "routine\n", "")
    monkeypatch.setattr(b, "_run_cli_killing_process_group", run)
    assert json.loads(b.browser_exec("print('routine')"))["success"]
    assert shown == ["task", "locked-task", "passkey"]
