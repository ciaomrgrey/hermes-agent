"""Present an explicitly handed-off local Chrome page; never launch or quit Chrome.

Shared by browser_exec's present(), vault human prompts, and the module CLI.
No Accessibility or Screen Recording grant: CDP handles windows/tabs, AppKit
handles application activation and verifies the frontmost PID.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from urllib.parse import urlsplit


class PresentationError(RuntimeError):
    pass


def local_endpoint(endpoint: str) -> bool:
    try:
        u = urlsplit(endpoint)
        return (u.scheme in {"http", "ws"} and u.hostname in {"127.0.0.1", "::1", "localhost"}
                and bool(u.port) and not (u.username or u.password or u.query or u.fragment))
    except ValueError:
        return False


def _jxa(body: str):
    result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e",
                             'ObjC.import("AppKit"); ' + body],
                            capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        raise PresentationError("AppKit operation failed: " + result.stderr.strip()[:300])
    return json.loads(result.stdout)


def _mac_state(pid=None):
    # NSScreen is bottom-left based; CDP uses top-left screen coordinates.
    # Use the primary screen, not mainScreen (which changes with key window).
    return _jxa('''var s=$.NSScreen.screens.objectAtIndex(0), f=s.frame, v=s.visibleFrame;
var a=$.NSWorkspace.sharedWorkspace.frontmostApplication;
var p=''' + json.dumps(pid) + ''';
var b=p === null ? null : $.NSRunningApplication.runningApplicationWithProcessIdentifier(p);
if (b && (!b || !/Chrom(e|ium)/.test(ObjC.unwrap(b.localizedName)))) throw Error("CDP PID is not a Chrome application");
JSON.stringify({frontmost_pid:Number(a.processIdentifier), browser_pid:p,
screen:{left:Math.round(v.origin.x), top:Math.round(f.size.height-v.origin.y-v.size.height),
width:Math.round(v.size.width), height:Math.round(v.size.height)}});''')


def _activate(pid):
    accepted = _jxa('var a=$.NSRunningApplication.runningApplicationWithProcessIdentifier(' + str(int(pid)) + '); '
                    'JSON.stringify(Boolean(a.activateWithOptions(3)));')
    if not accepted:
        raise PresentationError("macOS refused Chrome activation")


def _wait(read, accept, message, timeout):
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if accept(value):
            return value
        if time.monotonic() >= deadline:
            raise PresentationError(f"{message}; last readback: {value!r}")
        time.sleep(0.1)


def _select(cdp, selector):
    pages = [t for t in cdp("Target.getTargets").get("targetInfos", []) if t.get("type") == "page"]
    exact = [t for t in pages if t["targetId"] == selector]
    matches = exact or [t for t in pages if selector and selector in t.get("url", "")]
    if len(matches) != 1:
        raise PresentationError(f"Target selector matched {len(matches)} pages; pass an exact targetId")
    return matches[0]["targetId"]


def _on_screen(bounds, screen):
    return (bounds.get("windowState") == "normal" and bounds.get("width", 0) > 0 and bounds.get("height", 0) > 0
            and bounds.get("left", -99999) >= screen["left"]
            and bounds.get("top", -99999) >= screen["top"]
            and bounds["left"] + bounds["width"] <= screen["left"] + screen["width"]
            and bounds["top"] + bounds["height"] <= screen["top"] + screen["height"])


def present(cdp, selector: str, *, timeout=5.0, normalize_only=False):
    """cdp accepts method + keyword params (including optional sessionId).

    Call only for an intentional human handoff. normalize_only is for the
    operator's launch/restart path: it never activates a tab or application.
    """
    target = _select(cdp, selector)
    processes = [p for p in cdp("SystemInfo.getProcessInfo")["processInfo"] if p["type"] == "browser"]
    if len(processes) != 1:
        raise PresentationError("Could not uniquely identify Chrome's browser PID")
    pid = int(processes[0]["id"])
    screen = _mac_state(pid)["screen"]  # validate host/PID before changing anything
    window = cdp("Browser.getWindowForTarget", targetId=target)["windowId"]
    read_bounds = lambda: cdp("Browser.getWindowBounds", windowId=window)["bounds"]
    cdp("Browser.setWindowBounds", windowId=window, bounds={"windowState": "normal"})
    _wait(read_bounds, lambda b: b.get("windowState") == "normal", "Chrome did not leave fullscreen/minimised state", timeout)
    geometry = {"left": screen["left"] + 16, "top": screen["top"] + 16,
                "width": min(1280, screen["width"] - 32), "height": min(900, screen["height"] - 32)}
    if min(geometry["width"], geometry["height"]) < 100:
        raise PresentationError("No usable display bounds")
    cdp("Browser.setWindowBounds", windowId=window, bounds=geometry)
    bounds = _wait(read_bounds, lambda b: _on_screen(b, screen), "Chrome window is not normal and on-screen", timeout)
    if normalize_only:
        return {"success": True, "normalized_only": True, "browser_pid": pid, "window_id": window, "bounds": bounds}
    cdp("Target.activateTarget", targetId=target)
    _activate(pid)
    # document.visibilityState proves the selected tab, not merely an attached
    # debugging target; hasFocus additionally proves its window is the key one.
    sid = cdp("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
    try:
        def readback():
            state = _mac_state(pid)
            state["bounds"] = read_bounds()
            state["active"] = cdp("Runtime.evaluate", sessionId=sid, returnByValue=True,
                                  expression='document.visibilityState === "visible" && document.hasFocus()').get("result", {}).get("value") is True
            state["window"] = cdp("Browser.getWindowForTarget", targetId=target)["windowId"]
            return state
        state = _wait(readback, lambda r: r["frontmost_pid"] == pid and r["active"] and r["window"] == window
                      and _on_screen(r["bounds"], screen), "Handoff readback failed: frontmost PID, active tab or window bounds mismatch", timeout)
        return {"success": True, "browser_pid": pid, "frontmost_pid": state["frontmost_pid"],
                "active_target_id": target, "window_id": window, "bounds": state["bounds"]}
    finally:
        cdp("Target.detachFromTarget", sessionId=sid)


class Connection:
    """Short-lived browser-level CDP connection. No discovery, launch or fallback."""
    def __init__(self, endpoint):
        if not local_endpoint(endpoint):
            raise PresentationError("Presentation requires a local loopback CDP endpoint without credentials")
        from urllib.request import ProxyHandler, build_opener
        from websockets.sync.client import connect
        if endpoint.startswith("http:"):
            with build_opener(ProxyHandler({})).open(endpoint.rstrip("/") + "/json/version", timeout=5) as response:
                endpoint = json.load(response)["webSocketDebuggerUrl"]
            if not local_endpoint(endpoint):
                raise PresentationError("CDP discovery returned a non-local endpoint")
        self.ws = connect(endpoint, proxy=None, open_timeout=5, close_timeout=1)
        self.seq = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.ws.close()

    def __call__(self, method, **params):
        self.seq += 1
        message = {"id": self.seq, "method": method, "params": params}
        # sessionId is a CDP envelope field except for Target.detachFromTarget.
        if method != "Target.detachFromTarget" and "sessionId" in params:
            message["sessionId"] = params.pop("sessionId")
        self.ws.send(json.dumps(message))
        deadline = time.monotonic() + 10
        while True:
            response = json.loads(self.ws.recv(timeout=max(0.01, deadline - time.monotonic())))
            if response.get("id") != self.seq:
                if time.monotonic() >= deadline:
                    raise PresentationError("CDP response timed out")
                continue
            if "error" in response:
                raise PresentationError(f'{method}: {response["error"].get("message", "CDP failure")}')
            return response.get("result", {})


def present_endpoint(endpoint, selector, **kwargs):
    with Connection(endpoint) as cdp:
        return present(cdp, selector, **kwargs)


def present_supervised(task_id):
    """Use the vault's exact attached page, never the first matching login tab."""
    from tools.browser_supervisor import SUPERVISOR_REGISTRY
    supervisor = SUPERVISOR_REGISTRY.get(task_id)
    if supervisor is None:
        return {"success": False, "error": "No supervised page to present"}
    try:
        target = supervisor.current_target()
        return present_endpoint(supervisor.cdp_url, target)
    except Exception as exc:
        return {"success": False, "error": str(exc)[:300]}


def exec_preamble(endpoint):
    """Define one explicit handoff helper in the external browser-use interpreter.

    Load this exact installed/candidate module, not whichever Hermes happens to
    be on its sys.path. No side effects occur until the agent calls present().
    """
    from pathlib import Path
    return f'''\ndef present(reason="vnc"):
    """Raise the current page only when handing it to the human (login/2fa/consent/captcha/vnc)."""
    import importlib.util as _iu
    _spec = _iu.spec_from_file_location("_hermes_present", {str(Path(__file__).resolve())!r})
    _p = _iu.module_from_spec(_spec)
    _spec.loader.exec_module(_p)
    _target = current_tab()["targetId"]
    _result = _p.present_endpoint({endpoint!r}, _target)
    _result["reason"] = reason
    print("HERMES_BROWSER_PRESENT=" + __import__("json").dumps(_result))
    return _result
'''


def exec_trailer():
    # Read-only identity capture for the handoff hook; failure must not break a
    # routine browser operation (closed tabs / cloud backends may lack CDP).
    return '''
try:
    print("HERMES_BROWSER_PAGE=" + __import__("json").dumps({"target_id": current_tab()["targetId"]}))
except Exception:
    pass
'''


def page_context(stdout, endpoint):
    lines, page = [], None
    for line in stdout.splitlines(keepends=True):
        if line.startswith("HERMES_BROWSER_PAGE="):
            try:
                target = json.loads(line.split("=", 1)[1])["target_id"]
                if local_endpoint(endpoint) and isinstance(target, str) and target:
                    page = {"target_id": target, "cdp_url": endpoint}
            except (ValueError, KeyError, TypeError):
                pass
        else:
            lines.append(line)
    return "".join(lines), page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="exact targetId or unique URL substring")
    parser.add_argument("--cdp-url", required=True, help="existing local browser CDP endpoint")
    parser.add_argument("--normalize-only", action="store_true", help="launch/restart setup only; do not activate tab or app")
    args = parser.parse_args()
    try:
        result = present_endpoint(args.cdp_url, args.target, normalize_only=args.normalize_only)
    except Exception as exc:
        print(json.dumps({"success": False, "error": str(exc)[:300]}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
