---
title: Existing home-conversation injection
---

# Existing home-conversation injection

A background plugin process can request an agent turn in an already-existing
home conversation through the local gateway control socket. This is not a new
session, an outbound-only message, or a Bot Chat redirect.

Use `gateway.host_attach.host_gateway_serving(profile)` to locate the live
serving host (including multiplex deployments), then call
`gateway.control_socket.query_gateway_control(host.home, "inject-home-message",
params=..., timeout=15)` with these required string fields:

- `profile`: exact served profile name.
- `platform`: platform name, for example `telegram`.
- `plugin_id`: plugin identifier whose injection consent is checked.
- `content`: internal handoff text, nonempty and at most 16,000 characters.

Optionally supply `expected_source` with exactly three nonempty string fields:
`chat_id`, `user_id`, and `chat_type`. The gateway compares all three against the
restored source copy immediately before dispatch. A mismatch refuses admission;
it cannot redirect to a different conversation or relax authorization. Use this
when a mutable configured home is not sufficient proof of the intended recipient.
The caller supplies its independently trusted identity; the core has no
estate-specific recipient or DM policy. Malformed constraints fail before scheduling.

The target profile must explicitly set
`plugins.entries.<plugin_id>.allow_gateway_injection: true`. An explicit
`enabled: false` denies injection. The control socket remains local-user-only;
this is not an internet-facing authentication mechanism. It reuses the existing
local control transport and does not add a listener or a polling mailbox.

The gateway resolves the profile's configured home channel, then requires one
unambiguous existing routing entry for that platform/chat/thread/profile. No
entry is created if none exists. It restores the stored transport identity,
revalidates current sender authorization, and calls the native adapter admission
path with strict key/ID pins. Internal input cannot execute gateway slash
controls. Busy conversations use the existing native queue rather than replacing
an in-flight user message. A route changed by `/new` fails closed.

Result `status: admitted` carries `profile`, `session_key`, `session_id`,
`platform`, `chat_id`, and `thread_id`. It proves adapter admission only: not model
execution, a completed reply, or deployment approval. A rejected admission has
`status: rejected` and an error. Timeout/unexpected failure has `status: unknown`;
transport failure can return `None`. Never interpret uncertainty as permission
to replay: the gateway might already have accepted the input.

Callers own durable once-per-event intent, deduplication, audit and fallback.
The verb itself is not idempotent and does not retry. Queued work remains subject
to the native adapter's lifecycle; admission is not a crash-proof durable-turn
receipt. The external release-after-review plugin is one concrete consumer.

The synchronous handler must run on the control executor, not the gateway loop.
The current Windows pipe handler executes inline on the loop and therefore
fails closed for this verb; callers must use their fallback on that topology.
POSIX socket execution is covered by the real-socket tests. No Windows live
injection claim is made.

Implementation: `gateway/run_home_injection.py`; integration registration in
`gateway/run.py`; strict pinned/admission mode of
`GatewayRunner._dispatch_plugin_message_injection` in `gateway/run_inbound.py`.
Tests: `tests/gateway/test_home_message_injection.py` and existing plugin-message,
busy-wake, control-socket and multiplex transport suites.
