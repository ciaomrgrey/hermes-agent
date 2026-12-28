# Kanban workspace-evidence guard (t_e86fa241)

The shared completion-gate plugin now registers a native `pre_tool_call` hook
for `kanban_complete` and `kanban_request_review`. This runs before the tool
handler can mutate a card or prune its scratch workspace; the existing
`before_turn_end` claim checker runs too late to prevent that loss.

The validator scans `summary`, legacy `result`, and every string key/value in
nested JSON `metadata`. It rejects citations containing either the POSIX path
segment `kanban/boards/<board>/workspaces/` or `workspaces/t_<suffix>`.
Top-level `artifacts` is deliberately not scanned: the kernel copies those
files before closing the task. A repeated citation in metadata is still
rejected even when the same file is also in artifacts. Nested metadata named
`artifacts` does not gain the exemption.

The error gives the repair: use `kanban_attach` first and cite its attachment
id, use a genuinely retained profile-local file, or put sources only in the
top-level artifacts list and omit the temporary pointer from the handoff.
No arbitrary user text is echoed into the error. Arguments are never rewritten.
There is no LLM, network call, database write, profile filter, or retry budget.
The guard is active whenever this plugin is loaded, independently of the
`settings.enabled` switch for optional LLM claim verification. Normal native
plugin enable/disable remains the outer activation gate.

## Review and installation boundary

Cody builds; Gurney reviews the exact commit on this card; John installs and
checks the next natural completion. This candidate performs no installation,
profile edits, restart, core patch, or upgrade. The native pre-tool contract
already exists in the pinned runtime.

Use ONLY the release patch's three runtime files:
- `__init__.py` (register the additional hook)
- `plugin.yaml` (declare the hook)
- `workspace_evidence.py` (pure validator)

The distribution base is 2161005879c289213e86d84edbfb0873078794cc. The live
package also contains unrelated post-close auditing changes in gate.py and
post_close.py, plus README additions. Do NOT replace the whole package from
this distribution branch. The release patch strips `external/completion-gate/`
with `-p3`; John must dry-run it against a staged copy, then apply exactly the
reviewed changes through the release procedure. Preserve all other files and
existing settings. All 12 currently discovered profile plugin links target
`/Users/claudia/hermes/home/plugins/completion-gate`. Read back native discovery
and pre-tool registration for every served profile after activation; a source
PASS is not proof of loaded runtime or user-visible acceptance.

Rollback: reverse only this release patch (or restore its three runtime files
from the operator's pre-install backup), leaving all other plugin files, config
and databases unchanged. Reload/restart through the normal owner-controlled
release procedure. Removing the plugin is not the rollback.

## Verification

`tests/plugins/test_completion_gate_workspace_evidence.py` stages the package
via native discovery. The fixture contains the persisted summary and full
metadata of t_8cfb397c run 4785, including the original offending pointer.
No real task id is sent to a handler. Both tools are exercised through the
actual model_tools dispatcher into an isolated real board: rejection preserves
running status; an attachment-id correction succeeds; artifacts-only repair
succeeds and the copied file bytes are read back from durable attachments.
A→B→A managers prove no profile filter/cache coupling. Negative controls cover
attachments, profile-local references, unrelated tools and similar path names.

Use the existing hermes-agent-candidate-testing isolated runner for these tests
and the full completion-gate suites. It strips inherited environment, uses a
throwaway home outside the live Hermes root, and checks the shared auth sentinel.
The initial direct focused run was outside that runner: its 66 non-board tests
passed, and the native guard correctly refused both fixture DBs under the real
Hermes root. Subsequent native-board tests use the reviewed isolated runner;
no test guard was removed or bypassed.

## Limits

This is a lexical retention rule for the two requested tool calls, not a
filesystem sandbox or proof that an attachment exists. It intentionally rejects
historical/explanatory temporary-path mentions in terminal handoffs too. It
does not resolve symlinks, environment variables, URL encodings, alternative
separators, or intercept direct Python/CLI board writes. Plugin discovery must
be enabled in each served profile; no plugin can enforce policy when not loaded.
