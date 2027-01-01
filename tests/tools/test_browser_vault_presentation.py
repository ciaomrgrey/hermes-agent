"""Presentation follows an actionable prompt, never an unattended vault error."""
import json
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.mark.parametrize("route", ["save", "code", "no_code", "unlock", "locked_fill", "missing", "relocked_meta", "relocked_secret"])
@pytest.mark.parametrize("available,installed", [(False, False), (False, True), (True, False), (True, True)])
def test_vault_presentation_requires_actionable_prompt(monkeypatch, route, available, installed):
    from agent import vault_backends as backends
    from agent.vault_backends import unlock
    from tools import browser_present as presenter, browser_vault_tool as vault
    from tools.registry import registry

    events = []
    monkeypatch.setattr(presenter, "present_supervised", lambda tid: events.append(("present", tid)) or {"success": True})
    monkeypatch.setattr(vault, "_focus_bound_origin", lambda *a: "https://fixture.test")
    monkeypatch.setattr(vault, "_current_page_origin", lambda *a: "https://fixture.test")
    controls = [] if route == "no_code" else [{"index": 0, "autocomplete": "one-time-code", "type": "text"}]
    if route == "relocked_secret":
        controls = [{"index": 0, "type": "password"}]
    monkeypatch.setattr(vault, "_eval_js", lambda *a: {"success": True, "result": controls})
    monkeypatch.setattr(unlock, "can_prompt_here", lambda: available)

    def prompt(*args) -> Any:
        events.append(("prompt", route))
        return ""  # cancel: no credential is read, stored or filled

    for setter in (unlock.set_unlock_prompt_callback, unlock.set_save_login_prompt_callback, unlock.set_code_prompt_callback):
        setter(prompt if installed else None)
    meta = SimpleNamespace(kind="login", origin="https://fixture.test", allowed_origins=[])
    def relocked(*args):
        raise backends.UnlockRequired(backend)
    backend: Any = SimpleNamespace(name="bitwarden", display_name="Fixture vault", needs_unlock=True,
                              is_unlocked=lambda: route not in ("unlock", "locked_fill"),
                              get_meta=relocked if route == "relocked_meta" else lambda h: meta,
                              resolve_password=relocked)
    monkeypatch.setattr(backends, "enabled_backends", lambda: [backend])
    monkeypatch.setattr(backends, "backend_for_handle", lambda h: None if route == "missing" else backend)
    tools = {"save": ("browser_vault_save_login", {}), "code": ("browser_vault_enter_code", {}),
             "no_code": ("browser_vault_enter_code", {}), "unlock": ("browser_vault_unlock", {"backend": "bitwarden"})}
    name, args = tools.get(route, ("browser_vault_fill", {"handle": "bw:fixture"}))
    try:
        entry = registry.get_entry(name)
        assert entry is not None
        result = json.loads(entry.handler(args, task_id="fixture-task"))
        assert not result["success"]
        if route in ("save", "code", "unlock", "locked_fill") and available and installed:
            assert events == [("present", "fixture-task"), ("prompt", route)]
        else:
            assert events == []
            assert "presentation" not in result
    finally:
        unlock.set_unlock_prompt_callback(None)
        unlock.set_save_login_prompt_callback(None)
        unlock.set_code_prompt_callback(None)


@pytest.mark.parametrize("surface", ["gateway", "api", "cli_callback", "cli_tty", "toolkit_missing", "headless", "cron", "single_query", "unattended"])
@pytest.mark.parametrize("installed", [False, True])
def test_payment_presents_at_prompt_boundary_only(monkeypatch, surface, installed):
    from agent import vault_backends as backends
    from tools import approval, approval_context as ctx, approval_prompt as prompts
    from tools import browser_present as presenter, browser_vault_tool as vault
    from tools.registry import registry
    from prompt_toolkit.application import current

    events = []
    monkeypatch.setattr(presenter, "present_supervised", lambda tid: events.append("present") or {"success": True})
    monkeypatch.setattr(vault, "_focus_bound_origin", lambda *a: "https://fixture.test")
    meta = SimpleNamespace(kind="payment", origin="https://fixture.test", label="Fixture card", allowed_origins=[])
    backend = SimpleNamespace(needs_unlock=False, get_meta=lambda h: meta)
    monkeypatch.setattr(backends, "backend_for_handle", lambda h: backend)
    monkeypatch.setattr(ctx, "get_current_session_key", lambda: "fixture-session")
    monkeypatch.setattr(ctx, "_get_session_platform", lambda: "api_server" if surface == "api" else "cli")
    monkeypatch.setattr(ctx, "_is_gateway_approval_context", lambda: surface == "gateway")
    monkeypatch.setattr(ctx, "_is_cron_approval_context", lambda: surface == "cron")
    monkeypatch.setattr(ctx, "_is_single_query_approval_context", lambda: surface == "single_query")
    monkeypatch.setattr(ctx, "_is_unattended_platform_approval_context", lambda: surface in ("api", "unattended"))
    monkeypatch.setattr(approval, "_gateway_notify_cb", lambda key: object() if installed else None)

    def ask(*args, **kwargs):
        events.append("prompt")
        return "deny"

    monkeypatch.setattr(ctx, "_resolve_cli_approval_callback", lambda: ask if installed else None)
    monkeypatch.setattr(prompts._gw, "_await_gateway_decision", lambda *a, **k: {"resolved": True, "choice": ask()})
    monkeypatch.setattr(prompts.sys.stdin, "isatty", lambda: surface == "cli_tty")
    monkeypatch.setattr(current, "get_app_or_none", lambda: object() if surface == "toolkit_missing" else None)
    monkeypatch.setattr(prompts, "_read_choice", lambda *a: ask())
    entry = registry.get_entry("browser_vault_fill")
    assert entry is not None
    result = json.loads(entry.handler({"handle": "fixture-card"}, task_id="fixture-task"))
    assert result["error_type"] == "payment_declined"
    actionable = ((surface in ("gateway", "api") and installed)
                  or (surface in ("cli_callback", "cli_tty", "toolkit_missing", "headless") and installed)
                  or surface == "cli_tty")
    if actionable:
        assert events == ["present", "prompt"]
    else:
        assert "present" not in events
