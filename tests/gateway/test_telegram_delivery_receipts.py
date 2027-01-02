"""Transport ACKs, not persisted model output or previews, establish reply receipts."""
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway import delivery_ledger as dl
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from gateway.turn_context import TurnContext
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", [
    "normal", "queued", "redelivery", "stream", "stream_split", "stream_legacy",
    "stream_commentary", "stream_unrelated",
])
@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("platform", [Platform.TELEGRAM, Platform.SLACK])
async def test_reply_receipt_requires_transport_ack(tmp_path, monkeypatch, lane, success, platform, enabled):
    monkeypatch.setattr(dl, "_db_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(dl, "ledger_enabled", lambda: enabled)
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._owner_profile = "receipt-owner"
    adapter._rich_send_disabled = True
    bot = MagicMock()
    bot.send_chat_action = AsyncMock()
    bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=8123))
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=8123))
    adapter._bot = bot
    if not success:
        # A timed-out send is ambiguous and must not generate a receipt or an inline retry.
        bot.send_message.side_effect = TimeoutError("Timed out")
    if platform != Platform.TELEGRAM:
        adapter.platform = platform
        adapter.send = AsyncMock(return_value=SendResult(success=success, message_id="8123"))
    source = SessionSource(platform=platform, chat_id="4242", thread_id="19", profile="receipt-owner")
    event = MessageEvent(text="question", source=source, message_id="71")
    key = f"agent:receipt-owner:{platform.value}:4242:19"
    text = "Please approve this request"
    runner = GatewayRunner.__new__(GatewayRunner)
    if lane == "normal":
        adapter._message_handler = AsyncMock(return_value=text)
        await adapter._process_message_background(event, key)
    elif lane == "queued":
        await runner._send_queued_final_text(adapter, source, text, {"thread_id": "19"}, None, key, "71")
    elif lane == "redelivery":
        oid = dl.compute_obligation_id(key, "71", text)
        dl.record_obligation(obligation_id=oid, session_key=key, platform=platform.value,
                             chat_id="4242", thread_id="19", content=text, adapter_profile="receipt-owner")
        dl.mark_failed(oid, "send_path_degraded")
        runner._obligation_adapter = AsyncMock(return_value=adapter)
        runner._arm_flood_timers_for_waiting_rows = AsyncMock()
        count = await runner._redeliver_claimed_obligations([dict(
            obligation_id=oid, content=text, platform=platform.value, chat_id="4242",
            thread_id="19", attempts=1, needs_marker=True)])
        assert count == int(success)
    else:
        consumer = GatewayStreamConsumer(adapter, "4242", StreamConsumerConfig(buffer_only=True, cursor=""),
                                         metadata={"thread_id": "19"})
        if lane in {"stream_commentary", "stream_unrelated"}:
            consumer.on_commentary(text if lane == "stream_commentary" else "An unrelated update")
            consumer.finish()
        else:
            consumer.on_delta(text)
            consumer.finish(text)
        await consumer.run()
        if lane == "stream_split":
            consumer._turn_split_delivery = True
        if lane == "stream_legacy":
            consumer._delivered_final_text = None
        ctx = TurnContext(source=source, session_key=key, inbound_message_id="71",
                          stream_consumer_holder=[consumer])
        result = {"final_response": text}
        await runner._run_agent_mark_streamed_delivery(result, ctx)
        assert bool(result.get("already_sent")) == (success and lane != "stream_unrelated")
        await runner._run_agent_mark_streamed_delivery(result, ctx)  # repeated confirmation is idempotent
    with dl._connect() as conn:
        rows = conn.execute("SELECT state, platform_message_id, session_key, chat_id, thread_id, "
                            "content, adapter_profile FROM delivery_obligations").fetchall()
    no_receipt_row = (not enabled and lane != "redelivery") or (
        lane.startswith("stream") and (not success or platform != Platform.TELEGRAM
                                       or lane in {"stream_split", "stream_legacy", "stream_unrelated"}))
    if no_receipt_row:
        assert rows == []  # no new obligation for a failed preview or another platform
    else:
        assert rows == [("delivered" if success else "failed",
                         "8123" if success and platform == Platform.TELEGRAM else None,
                         key, "4242", "19", text, "receipt-owner")]
    if platform == Platform.TELEGRAM:
        if lane.startswith("stream") and not success:
            assert bot.send_message.await_count >= 1
        else:
            bot.send_message.assert_awaited_once()


@pytest.mark.parametrize("message_id", [None, "", "0", "-1", "__no_edit__", "12.3", " 12", "12\n", True, 0, "１２", "012"])
def test_migration_never_invents_or_normalizes_receipts(tmp_path, monkeypatch, message_id):
    path = tmp_path / "state.db"
    monkeypatch.setattr(dl, "_db_path", lambda: path)
    # Pre-upgrade schema with an already-delivered row: migration must leave it unknown.
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE delivery_obligations (
            obligation_id TEXT PRIMARY KEY, session_key TEXT NOT NULL, platform TEXT NOT NULL,
            chat_id TEXT NOT NULL, thread_id TEXT, content TEXT NOT NULL, state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            owner_pid INTEGER, owner_started_at INTEGER, last_error TEXT, adapter_profile TEXT)""")
        conn.execute("INSERT INTO delivery_obligations VALUES "
                     "('old', 'sk', 'telegram', '4242', NULL, 'old ask', 'delivered', 0, ?, ?, NULL, NULL, NULL, 'default')",
                     (time.time(), time.time()))
    with dl._connect() as conn:
        assert conn.execute("SELECT platform_message_id FROM delivery_obligations WHERE obligation_id='old'").fetchone() == (None,)
    dl.record_obligation(obligation_id="new", session_key="sk", platform="telegram", chat_id="4242",
                         thread_id=None, content="new ask")
    dl.mark_delivered("new", platform_message_id=message_id)
    with dl._connect() as conn:
        assert conn.execute("SELECT platform_message_id FROM delivery_obligations ORDER BY obligation_id").fetchall() == [(None,), (None,)]
