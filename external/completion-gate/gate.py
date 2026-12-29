"""Append-only evidence and atomic, persistent block reservations."""
from __future__ import annotations

import hashlib
import json
import logging
import math
from pathlib import Path
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from collections import Counter
from .diagnostics import failure, sanitize

EVALUATED_ACTIONS = {"deliver", "block", "fail_open", "reentrant_pass", "gate_error"}

logger = logging.getLogger(__name__)
_evaluating = ContextVar("completion_gate_evaluating", default=False)
_deadline: ContextVar[float | None] = ContextVar("completion_gate_deadline", default=None)


_BUSY_POLL_SECONDS = 0.005
# Retry budget is per bounded window, not per chain lifetime: a long-lived session
# (a DM) must not exhaust max_blocks once and then fail open forever.
DEFAULT_BLOCK_WINDOW_SECONDS = 4 * 3600
# Escalation receipts that mean "no message can have left": only these re-arm the
# per-reason dedup. Anything else (sent, unverified, failed, in flight) may have
# delivered, so a repeat is suppressed to keep delivery at-most-once.
UNDELIVERED_ESCALATION = {"escalation_unavailable"}


def _is_busy(exc):
    text = str(exc).lower()
    return "locked" in text or "busy" in text


class DeadlineConnection(sqlite3.Connection):
    """Bound every lock wait by the single hook clock.

    SQLite's own busy handler overshoots short waits several-fold, so inside an
    evaluation the connection is opened with busy_timeout=0 and polls here
    instead. Clock expiry raises ``TimeoutError``; ``statement_budget`` (if set)
    additionally caps one statement's wait and then re-raises the busy error.
    """
    statement_budget = None

    def _remaining(self):
        deadline = _deadline.get()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError()

    def _bounded(self, operation, *args, **kwargs):
        deadline = _deadline.get()
        if deadline is None:
            return operation(self, *args, **kwargs)
        budget_end = None if self.statement_budget is None else time.monotonic() + self.statement_budget
        while True:
            self._remaining()
            try:
                return operation(self, *args, **kwargs)
            except sqlite3.OperationalError as exc:
                now = time.monotonic()
                if now >= deadline:
                    raise TimeoutError() from exc
                if not _is_busy(exc) or (budget_end is not None and now >= budget_end):
                    raise
                time.sleep(min(_BUSY_POLL_SECONDS, deadline - now,
                               *(() if budget_end is None else (budget_end - now,))))

    def execute(self, *args, **kwargs):
        return self._bounded(sqlite3.Connection.execute, *args, **kwargs)

    def commit(self):
        return self._bounded(sqlite3.Connection.commit)


def _failed_kinds(row):
    """Fixed artefact kinds of a block row's failed claims (no text, refs or hashes)."""
    try:
        claims = json.loads(row["claims"] or "[]")
    except (TypeError, ValueError):
        return []
    return sorted({c.get("artefact_kind", "unknown") for c in claims
                   if isinstance(c, dict) and c.get("verdict") == "failed"})


def outcome(action, results=(), block_count=0, escalation_reason=None, event_id=None, cause=None,
            history=(), turn=None):
    """The EVALUATED verdict for this candidate, for display-only consumers (append_turn_footer).

    ``action`` is always one of EVALUATED_ACTIONS, never escalation_*/advice_* bookkeeping.
    ``block_count`` is the chain retry budget; ``turn_blocks`` counts blocks of THIS turn only
    (rework reuses the turn_id), so an earlier turn's block never reads as a rewrite now.
    Carries counts and fixed identifiers only: no claim text, references, hashes or mismatches.
    """
    assert action in EVALUATED_ACTIONS
    verdicts = Counter(r.get("verdict") for r in results if isinstance(r, dict))
    turn_blocks = [r for r in history if turn is not None and r["turn_id"] == turn and r["action"] == "block"]
    last = max(turn_blocks, key=lambda r: r["id"]) if turn_blocks else None
    return {"action": action, "claims": {str(k): v for k, v in sorted(verdicts.items(), key=str)},
            "claim_count": sum(verdicts.values()), "block_count": int(block_count),
            "turn_blocks": len(turn_blocks), "last_block_failed_kinds": _failed_kinds(last) if last else [],
            "escalation_reason": escalation_reason, "event_id": event_id, "cause": cause}


def block_window(settings):
    try:
        value = float(settings.get("block_window_seconds", DEFAULT_BLOCK_WINDOW_SECONDS))
    except (TypeError, ValueError):
        return DEFAULT_BLOCK_WINDOW_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_BLOCK_WINDOW_SECONDS


def in_window(rows, settings, now=None):
    """Rows created inside the retry window ending ``now``."""
    start = (time.time() if now is None else now) - block_window(settings)
    return [r for r in rows if (r["created"] or 0) >= start]


def live_escalation_reasons(history):
    """Reasons of escalations that may have been delivered (dedup keys).

    The status row follows its escalation_pending row in the same chain. A pending
    row with no later status (timeout / crash mid-send) counts as possibly delivered.
    """
    reasons, ordered = set(), sorted(history, key=lambda r: r["id"])
    for index, row in enumerate(ordered):
        esc = json.loads(row["escalation"]) if row["escalation"] else None
        if not esc:
            continue
        status = None
        if row["action"] == "escalation_pending":
            status = next((r["action"] for r in ordered[index + 1:]
                           if r["turn_id"] == row["turn_id"] and r["action"].startswith("escalation_")
                           and r["action"] != "escalation_pending"), None)
        if status not in UNDELIVERED_ESCALATION:
            reasons.add(esc.get("reason"))
    return reasons


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def normalized(value):
    if isinstance(value, str):
        return " ".join(value.split()).casefold()
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, list):
        return [normalized(v) for v in value]
    return value


class Gate:
    def __init__(self, settings, *, extract, escalate=None, check=None):
        self.settings, self.extract = settings, extract
        self.escalate = escalate
        from .checks import bounded_check
        self.check = check or bounded_check
        self.path = Path(settings["db_path"])
        # Evaluated verdict of the last evaluate() call on this instance; None = not evaluated.
        self.last_outcome = None

    @contextmanager
    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        deadline = _deadline.get()
        remaining = 1 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        # Inside an evaluation DeadlineConnection owns the wait (busy_timeout=0).
        db = sqlite3.connect(self.path, timeout=1 if deadline is None else 0,
                             factory=DeadlineConnection)
        if deadline is not None:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        try:
            self.path.chmod(0o600)
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, created REAL, profile TEXT, task_id TEXT,
                turn_id TEXT, action TEXT, claims TEXT, block_count INTEGER,
                reason_hashes TEXT, escalation TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS events_chain ON events(profile,task_id)")
            # Serialize additive migration so concurrent first-use workers cannot race.
            db.execute("BEGIN IMMEDIATE")
            if 'diagnostics' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute("ALTER TABLE events ADD COLUMN diagnostics TEXT NOT NULL DEFAULT '{}'")
            db.execute("""CREATE TABLE IF NOT EXISTS block_card_audits (
                block_id INTEGER PRIMARY KEY, board_path TEXT NOT NULL,
                status_at_block TEXT NOT NULL, comment_id INTEGER,
                correction_event_id INTEGER, correction_comment_id INTEGER, corrected_at REAL
            )""")
            db.commit()
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def mark_advice(self, *, profile, task_id, marker):
        if marker not in {"advised", "tried"}:
            raise ValueError("advice marker must be advised or tried")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            history = self._history(db, profile, task_id)
            if marker == "tried" and not any(r["action"] == "advice_advised" for r in history):
                raise ValueError("record Gurney advice before marking it tried")
            if not any(r["action"] == "advice_" + marker for r in history):
                self._append(db, profile, task_id, "", "advice_" + marker, [],
                             sum(r["action"] == "block" for r in history))

    def events(self, *, resolve_corrections=False):
        if resolve_corrections:
            from .correction_audit import events
            rows = events(self.path)
        else:
            with self.connect() as db:
                rows = [dict(r) for r in db.execute("""SELECT e.*,
                    COALESCE(a.status_at_block IN ('done','blocked'),0) AS blocked_after_close,
                    a.corrected_at AS post_close_corrected_at, a.comment_id AS post_close_comment_id
                    FROM events e LEFT JOIN block_card_audits a ON a.block_id=e.id ORDER BY e.id""")]
        for row in rows:
            deadline = _deadline.get()
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError()
            for key in ("claims", "reason_hashes", "escalation", "diagnostics"):
                row[key] = json.loads(row[key])
        return rows

    def metrics(self, since=None, until=None):
        since = float(since) if since is not None else None
        until = float(until) if until is not None else None
        rows = [r for r in self.events(resolve_corrections=True)
                if (since is None or r["created"] >= since)
                and (until is None or r["created"] < until)]

        def aggregate(scoped):
            claims = [c for r in scoped for c in r["claims"]]
            unverified = sum(c["verdict"] == "unverified" for c in claims)
            actions = Counter(r["action"] for r in scoped)
            evaluated = sum(actions[action] for action in EVALUATED_ACTIONS)
            subtypes = Counter(c["subtype"] for c in claims if c.get("subtype"))
            causes = Counter()
            for row in scoped:
                if row["action"] == "gate_error":
                    data = row.get("diagnostics")
                    cause = (data or {}).get("cause") if isinstance(data, dict) else None
                    causes[cause or "unknown"] += 1
            # Error sentinels remain in claim coverage. Reliability instead uses
            # evaluated outcomes, never advice/escalation bookkeeping rows.
            return {"claims": len(claims), "unverified": unverified,
                    "unverified_rate": unverified / len(claims) if claims else 0.0,
                    "blocks": actions["block"],
                    "blocked_after_close": sum(r["blocked_after_close"] for r in scoped),
                    "blocked_after_close_uncorrected": sum(
                        r["blocked_after_close"] and r["post_close_corrected_at"] is None for r in scoped),
                    "escalations": sum(bool(r["escalation"]) for r in scoped),
                    "evaluated_turns": evaluated, "action_counts": dict(actions),
                    "gate_errors": actions["gate_error"],
                    "gate_error_rate": actions["gate_error"] / evaluated if evaluated else 0.0,
                    "gate_error_causes": dict(causes), "subtypes": dict(subtypes)}

        return {**aggregate(rows), "window": {"since": since, "until": until}, "per_profile": {
            profile: aggregate([r for r in rows if r["profile"] == profile])
            for profile in sorted({r["profile"] for r in rows})}}

    def receipt_binding(self, source_identity):
        """Return a prior reproduced exact-source receipt, if one survived replay/restart."""
        for row in reversed(self.events()):
            for claim in row["claims"]:
                if (claim.get("verdict") == "reproduced"
                        and claim.get("subtype") == "missing_chat_telegram_receipt"
                        and claim.get("source_identity") == source_identity
                        and isinstance(claim.get("receipt"), dict)):
                    return claim["receipt"]
        return None

    def _append(self, db, profile, task, turn, action, claims, count, hashes=(), escalation=None, diagnostics=None):
        cursor = db.execute("""INSERT INTO events
            (created,profile,task_id,turn_id,action,claims,block_count,reason_hashes,escalation,diagnostics)
            VALUES(?,?,?,?,?,?,?,?,?,?)""", (time.time(), profile, task, turn, action,
            json.dumps(claims), count, json.dumps(list(hashes)), json.dumps(escalation),
            json.dumps(sanitize(diagnostics) if diagnostics else {})))
        return cursor.lastrowid

    def _history(self, db, profile, task):
        return list(db.execute("SELECT * FROM events WHERE profile=? AND task_id=?", (profile, task)))

    def evaluate(self, answer, *, profile, task_id, turn_id, already_blocked=False, can_continue=True,
                 deadline=None, user_message=None):
        self.last_outcome = None
        if self.settings.get("enabled") is not True:
            return None
        if _evaluating.get():
            logger.info("Completion gate recursive invocation passed through")
            return None
        token = _evaluating.set(True)
        clock_token = _deadline.set(deadline)
        started = time.monotonic()
        try:
            if deadline is not None and started >= deadline:
                raise TimeoutError()
            if isinstance(user_message, str):
                from .escalation import message
                for event in self.events():
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError()
                    esc = event['escalation']
                    if esc and esc['target'] == profile and message({**esc, 'event_id': event['id']}) == user_message:
                        return None
            return self._evaluate(answer, profile, task_id, turn_id, already_blocked, can_continue, deadline)
        except Exception as exc:
            exhausted = deadline is not None and time.monotonic() >= deadline
            # Only diagnostic persistence may outlive the work clock (1s DB wait).
            _deadline.set(None)
            # Never record exceptions' messages, the answer or arbitrary reference values.
            diagnostics = failure(exc, elapsed=time.monotonic() - started)
            if exhausted:
                # The trusted parent clock supersedes the operation error. Keep
                # route/attempt/exit metadata, but normalize the class too so
                # every subsequent sanitizer derives the same timeout cause.
                diagnostics = sanitize({**diagnostics, 'exception_class': 'TimeoutError'})
            logger.warning("Completion gate failed open %s", json.dumps(diagnostics, sort_keys=True))
            try:
                with self.connect() as db:
                    count = sum(r["action"] == "block"
                                for r in in_window(self._history(db, profile, task_id), self.settings))
                    errored = [{"verdict": "unverified", "mismatch": "gate_error"}]
                    event_id = self._append(db, profile, task_id, turn_id, "gate_error", errored, count,
                                            diagnostics=diagnostics)
                    self.last_outcome = outcome("gate_error", errored, count, event_id=event_id,
                                                cause=sanitize(diagnostics)["cause"],
                                                history=self._history(db, profile, task_id), turn=turn_id)
            except Exception:
                logger.warning("Completion gate audit unavailable; delivery still allowed")
                self.last_outcome = outcome("gate_error", [{"verdict": "unverified"}],
                                            cause=sanitize(diagnostics)["cause"])
            return None
        finally:
            _deadline.reset(clock_token)
            _evaluating.reset(token)

    def _sync_card_block(self, block_id, correction_id=None, *, capture_status=False):
        from .post_close import sync
        # Like gate_error audit, persistence may use a bounded second after work.
        # Failure never changes the already-reserved block to fail-open.
        token = _deadline.set(time.monotonic() + 1)
        try:
            return sync(self, block_id, correction_id=correction_id, capture_status=capture_status)
        except Exception as exc:
            logger.warning("Completion gate card audit unavailable %s", failure(exc))
            return False
        finally:
            _deadline.reset(token)

    def _evaluate(self, answer, profile, task, turn, already_blocked, can_continue, deadline=None):
        def ensure_time():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError()
        ensure_time()
        with self.connect() as db:
            history = self._history(db, profile, task)
            ensure_time()
        turn_block = next((r for r in history if r["turn_id"] == turn and r["action"] == "block"), None)
        needs_correction = turn_block is not None and self._sync_card_block(turn_block["id"])
        if (already_blocked or turn_block is not None) and not needs_correction:
            with self.connect() as db:
                count = sum(r["action"] == "block" for r in in_window(history, self.settings))
                event_id = self._append(db, profile, task, turn, "reentrant_pass", [], count)
                self.last_outcome = outcome("reentrant_pass", (), count, event_id=event_id,
                                            history=history, turn=turn)
            return None
        # Post-close rewrites are assessed for the audit, never blocked a second time.
        # No database lock is held during extraction or I/O.
        results, failures = [], []
        for claim in self.extract(answer):
            ensure_time()
            checked = self.check(claim)
            ensure_time()
            verdict, mismatch = checked[:2]
            evidence = checked[2] if len(checked) > 2 and isinstance(checked[2], dict) else {}
            reason = digest([normalized(claim["claim"]), claim["artefact_kind"], claim["artefact_ref"], normalized(mismatch)])
            from .checks import BY_DESIGN, CHECKERS
            internal_kinds = {"chat_telegram_receipt", "inaction_followthrough"}
            known = CHECKERS.keys() | BY_DESIGN | internal_kinds
            kind = claim["artefact_kind"] if claim["artefact_kind"] in known else "unknown"
            results.append({"claim_hash": digest(claim), "artefact_kind": kind,
                            "verdict": verdict, "mismatch": mismatch, "reason_hash": reason,
                            **evidence})
            if verdict == "failed":
                failures.append((reason, claim, mismatch))
        ensure_time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            history = self._history(db, profile, task)
            ensure_time()
            all_blocks = [r for r in history if r["action"] == "block"]
            # Budget, repeat-reason and escalation dedup all use the bounded window.
            recent = in_window(history, self.settings)
            blocks = [r for r in recent if r["action"] == "block"]
            count = len(blocks)
            prior = {h for r in blocks for h in json.loads(r["reason_hashes"])}
            hashes = [f[0] for f in failures]
            action, escalation, reason = "deliver", None, None
            if any(r["turn_id"] == turn for r in all_blocks):
                action = "reentrant_pass"
            elif failures:
                repeat = bool(prior.intersection(hashes))
                ceiling = count >= max(0, int(self.settings.get("max_blocks", 2)))
                advice_failed = any(r["action"] == "advice_tried" for r in history)
                if repeat or ceiling or advice_failed or not can_continue:
                    action = "fail_open"
                    escalation = {"reason": "repeat_reason" if repeat else "retry_ceiling",
                                  "target": "gurney" if profile == "generalist" else "generalist",
                                  "profile": profile, "task_id": task, "block_count": count}
                    if not can_continue:
                        escalation["reason"] = "turn_budget_exhausted"
                    if advice_failed:
                        escalation.update(reason="advice_failed_again", target="gurney")
                    # Captured before dedup: a repeat escalation is not re-sent but the
                    # evaluated fail_open still has this reason.
                    reason = escalation["reason"]
                    if escalation["reason"] in live_escalation_reasons(recent):
                        escalation = None
                else:
                    action, count = "block", count + 1
            # Reserve the existing escalation/dedup key before I/O, without
            # prematurely recording an evaluated fail_open. Expiry must have one
            # outcome, gate_error, not fail_open followed by gate_error. This
            # append-only bookkeeping row also supplies the inbound event_id.
            pending = bool(escalation and self.escalate)
            event_id = self._append(db, profile, task, turn,
                                    "escalation_pending" if pending else action,
                                    [] if pending else results, count, hashes, escalation)
            evaluated_id = None if pending else event_id
        if pending:
            try:
                ensure_time()
                receipt = self.escalate({**escalation, "event_id": event_id})
                ensure_time()
                status = receipt.get("status", "unverified") if isinstance(receipt, dict) else "unverified"
            except TimeoutError:
                raise
            except Exception:
                ensure_time()
                status = "failed"
            with self.connect() as db:
                evaluated_id = self._append(db, profile, task, turn, action, results, count, hashes)
                self._append(db, profile, task, turn, "escalation_" + status, [], count)
        # Blocks recorded before this evaluation; a block written now is not a past rewrite.
        prior_rows = [r for r in history if r["action"] == "block"]
        self.last_outcome = outcome(action, results, count, reason, evaluated_id,
                                    history=prior_rows, turn=turn)
        if action == "block":
            self._sync_card_block(evaluated_id, capture_status=True)
            return {"action": "block", "message": "Completion evidence mismatch:\n" + "\n".join(
                f"{claim['claim']} [{claim['artefact_ref']}]: {mismatch}" for _, claim, mismatch in failures
            ) + "\nReproduce/fix these artefacts or correct the claim. Do not retry unsafe operations."}
        correction_passed = all(r["verdict"] == "reproduced" or
                                (r["verdict"] == "unverified" and r["mismatch"] == "unverifiable_by_design")
                                for r in results)
        if turn_block is not None and needs_correction and action == "reentrant_pass" and correction_passed:
            self._sync_card_block(turn_block["id"], correction_id=evaluated_id)
        return None
