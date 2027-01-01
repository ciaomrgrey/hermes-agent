"""Opt-in real-host acceptance. Never restarts Chrome or touches credentials.

Run: env -u HERMES_SINGLE_QUERY_SESSION BU_CDP_URL=http://127.0.0.1:PORT python evals/browser_present_live.py
The opt-in harness registers a fake prompt surface that declines without a code;
run outside cron/-q context so that callback is actionable. No human is prompted.
Creates and closes only its own test tab/window; restores the original front app.
"""
import json
import io
import logging
import os
from pathlib import Path
import sys
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.browser_present import Connection, _activate, _jxa, _mac_state, _wait, present_endpoint
from tools.browser_use_cli import browser_exec
from tools.browser_vault_tool import browser_vault_enter_code
from tools.browser_supervisor import SUPERVISOR_REGISTRY


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'<!doctype html><title>Hermes handoff acceptance fixture</title><h1>Test page - no credentials</h1><input autocomplete="one-time-code" aria-label="Test code - leave empty">'
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def main():
    endpoint = os.environ["BU_CDP_URL"]
    original = _mac_state()["frontmost_pid"]
    background_pid = _jxa('JSON.stringify(Number($.NSRunningApplication.runningApplicationsWithBundleIdentifier("com.apple.finder").objectAtIndex(0).processIdentifier))')
    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    evidence = {"module": str(Path(__file__).resolve()), "original_frontmost_pid": original, "background_pid": background_pid}
    target = None
    try:
        with Connection(endpoint) as cdp:
            target = cdp("Target.createTarget", url=url, newWindow=True, background=True)["targetId"]
            window = cdp("Browser.getWindowForTarget", targetId=target)["windowId"]
            evidence["target_id"] = target
            def set_fixture_state(state):
                # macOS reports 'normal' before its fullscreen animation will
                # accept a new minimize request. Reapply only fixture setup,
                # bounded by readback; the presenter itself is never retried.
                cdp("Browser.setWindowBounds", windowId=window, bounds={"windowState": state})
                return cdp("Browser.getWindowBounds", windowId=window)["bounds"]
            for state in ("fullscreen", "minimized"):
                before = _wait(lambda: set_fixture_state(state),
                               lambda b: b["windowState"] == state, f"fixture {state} state failed", 5)
                _activate(background_pid)
                _wait(lambda: _mac_state()["frontmost_pid"], lambda p: p == background_pid, "could not background Chrome", 5)
                result = present_endpoint(endpoint, target)
                evidence[state] = {"before": before, "before_frontmost_pid": background_pid, "after": result}
                assert result["success"] and result["frontmost_pid"] == result["browser_pid"]

            # Real browser_exec, actual installed browser-use CLI, candidate module.
            # Named daemon keeps this acceptance run off other agents' sessions.
            setup = json.loads(browser_exec(f"# Select isolated acceptance fixture\nswitch_tab({target!r})\nprint(page_info()['title'])", task_id="present-live", session="cody-present-test"))
            assert setup["success"], setup
            assert setup["browser_page"]["target_id"] == target, setup
            _activate(background_pid)
            before = _wait(lambda: _mac_state()["frontmost_pid"], lambda p: p == background_pid, "fixture background failed", 5)
            routine = json.loads(browser_exec("# Read fixture without foreground activation\nprint(page_info()['title'])", task_id="present-live", session="cody-present-test"))
            after = _mac_state()["frontmost_pid"]
            evidence["routine_browser_exec"] = {"before_pid": before, "after_pid": after, "result": routine}
            assert routine["success"] and after == before, routine

            explicit = json.loads(browser_exec("# Hand off test page to the human\npresent('vnc')", task_id="present-live", session="cody-present-test"))
            evidence["explicit_handoff"] = explicit
            assert explicit["success"], explicit

            # An unavailable prompt is NOT a handoff: it must keep Finder front.
            from agent.vault_backends import unlock
            _activate(background_pid)
            _wait(lambda: _mac_state()["frontmost_pid"], lambda p: p == background_pid,
                  "vault background fixture failed", 5)
            receipt = json.loads(browser_vault_enter_code(task_id="present-live"))
            after = _mac_state()["frontmost_pid"]
            evidence["vault_unattended"] = {"result": receipt, "before_pid": background_pid, "after_pid": after}
            assert receipt["error_type"] == "prompt_unavailable" and "presentation" not in receipt, receipt
            assert after == background_pid

            # Exercise the actual prompt route with registered surface callbacks.
            # The fixture callback verifies focus BEFORE declining; it never asks
            # Lars or supplies a code, and the presenter/CDP are not mocked.
            prompt_readbacks = []
            def decline_fixture_code(site, hint):
                supervisor = SUPERVISOR_REGISTRY.get("present-live")
                assert supervisor is not None
                readback = {"frontmost_pid": _mac_state()["frontmost_pid"],
                            "browser_pid": result["browser_pid"],
                            "active_target_id": supervisor.current_target(),
                            "bounds": cdp("Browser.getWindowBounds", windowId=window)["bounds"],
                            "visible": supervisor.evaluate_runtime("document.visibilityState === 'visible'")}
                assert readback["frontmost_pid"] == readback["browser_pid"]
                assert readback["active_target_id"] == target
                assert readback["bounds"]["windowState"] == "normal"
                assert readback["visible"].get("ok") and readback["visible"].get("result") is True
                prompt_readbacks.append(readback)
                return ""
            unlock.set_unlock_prompt_callback(lambda *args: "")
            unlock.set_code_prompt_callback(decline_fixture_code)
            try:
                assert unlock.can_prompt_here(), "fixture callback is not actionable in this context"
                receipt = json.loads(browser_vault_enter_code(task_id="present-live"))
                assert receipt["error_type"] == "code_declined", receipt
                assert len(prompt_readbacks) == 1
                evidence["vault_handoff"] = {"result": receipt, "prompt_readbacks": prompt_readbacks,
                                              "surface": "registered fixture callback (declines; no human or secrets)"}
            finally:
                unlock.set_code_prompt_callback(None)
                unlock.set_unlock_prompt_callback(None)

            _activate(background_pid)
            normalized = present_endpoint(endpoint, target, normalize_only=True)
            assert _mac_state()["frontmost_pid"] == background_pid
            evidence["normalize_no_activation"] = normalized

            # Load the separately packaged estate hook through native discovery,
            # not register() directly. Only temporary profile configuration.
            if len(sys.argv) > 1:
                from hermes_cli.plugins import PluginManager
                from hermes_constants import set_hermes_home_override, reset_hermes_home_override
                with tempfile.TemporaryDirectory(dir=os.environ["TMPDIR"]) as home:
                    plugin = Path(home) / "plugins" / "browser-handoff"
                    shutil.copytree(sys.argv[1], plugin, ignore=shutil.ignore_patterns("__pycache__"))
                    (Path(home) / "config.yaml").write_text("plugins:\n  enabled: [browser-handoff]\n")
                    token = set_hermes_home_override(home)
                    log = io.StringIO()
                    handler = logging.StreamHandler(log)
                    root = logging.getLogger()
                    old_level = root.level
                    root.addHandler(handler)
                    root.setLevel(logging.INFO)
                    try:
                        manager = PluginManager()
                        manager.discover_and_load()
                        assert manager._plugins["browser-handoff"].enabled
                        manager.invoke_hook("post_tool_call", tool_name="browser_exec", result=json.dumps(routine),
                                            session_id="live-hook", turn_id="live-turn")
                        _wait(lambda: set_fixture_state("fullscreen"),
                              lambda b: b["windowState"] == "fullscreen", "hook fixture failed", 5)
                        _activate(background_pid)
                        out = manager.invoke_hook("transform_llm_output", response_text="Please VNC into Claudia-2 to sign in.",
                                                  session_id="live-hook", turn_id="live-turn")
                        assert not any(isinstance(r, str) and "not ready" in r for r in out), out
                        receipts = [json.loads(line.split("Browser human-handoff readback: ", 1)[1])
                                    for line in log.getvalue().splitlines() if "Browser human-handoff readback: " in line]
                        assert len(receipts) == 1 and receipts[0]["active_target_id"] == target
                        evidence["native_output_hook"] = receipts[0]
                    finally:
                        root.removeHandler(handler)
                        root.setLevel(old_level)
                        reset_hermes_home_override(token)
        print(json.dumps(evidence, indent=2))
    finally:
        SUPERVISOR_REGISTRY.stop("present-live")
        if target:
            with Connection(endpoint) as cdp:
                cdp("Target.closeTarget", targetId=target)
        server.shutdown()
        server.server_close()
        _activate(original)


if __name__ == "__main__":
    main()
