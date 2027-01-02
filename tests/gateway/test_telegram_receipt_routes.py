"""A successful rerouted delivery must not certify the originally requested topic."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest

from gateway import delivery_ledger as dl
from gateway.config import Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.stream_consumer import GatewayStreamConsumer, StreamConsumerConfig
from gateway.turn_context import TurnContext
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["normal", "queued", "recovery", "stream", "commentary",
                                  "edit", "fresh", "empty_fallback", "continuation", "chunk"])
@pytest.mark.parametrize("fallback", [False, True])
async def test_receipt_requires_accepted_topic(tmp_path, monkeypatch, lane, fallback):
    monkeypatch.setattr(dl, "_db_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._rich_send_disabled = True
    adapter._owner_profile = "receipt-owner"
    bot = MagicMock()
    bot.send_chat_action = AsyncMock()
    bot.delete_message = AsyncMock(return_value=True)
    accepted = []

    async def send(**kwargs):
        if fallback and kwargs.get("message_thread_id") is not None:
            raise BadRequest("Message thread not found")
        mid = 8123 + len(accepted)
        accepted.append((mid, kwargs))
        return SimpleNamespace(message_id=mid)

    async def edit(**kwargs):
        assert any(mid == kwargs["message_id"] for mid, _ in accepted)
        return SimpleNamespace(message_id=kwargs["message_id"])

    bot.send_message = AsyncMock(side_effect=send)
    bot.edit_message_text = AsyncMock(side_effect=edit)
    adapter._bot = bot
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100123", thread_id="19",
                           chat_type="group", profile="receipt-owner")
    event = MessageEvent(text="question", source=source, message_id="71")
    key = "agent:receipt-owner:telegram:-100123:19"
    text = "Please approve this request"
    runner = GatewayRunner.__new__(GatewayRunner)
    if lane == "normal":
        adapter._message_handler = AsyncMock(return_value=text)
        await adapter._process_message_background(event, key)
    elif lane == "queued":
        await runner._send_queued_final_text(adapter, source, text, {"thread_id": "19"}, None, key, "71")
    elif lane == "recovery":
        oid = dl.compute_obligation_id(key, "71", text)
        dl.record_obligation(obligation_id=oid, session_key=key, platform="telegram",
                             chat_id=source.chat_id, thread_id=source.thread_id, content=text,
                             adapter_profile="receipt-owner")
        dl.mark_failed(oid, "send_path_degraded")
        runner._obligation_adapter = AsyncMock(return_value=adapter)
        runner._arm_flood_timers_for_waiting_rows = AsyncMock()
        assert await runner._redeliver_claimed_obligations([dict(
            obligation_id=oid, platform="telegram", chat_id=source.chat_id, thread_id="19",
            content=text, attempts=1, needs_marker=True)]) == 1
    else:
        consumer = GatewayStreamConsumer(adapter, source.chat_id,
                                         StreamConsumerConfig(buffer_only=True, cursor=""),
                                         metadata={"thread_id": source.thread_id})
        if lane in {"stream", "commentary"}:
            if lane == "commentary":
                consumer.on_commentary(text)
                consumer.finish()
            else:
                consumer.on_delta(text)
                consumer.finish(text)
            await consumer.run()
        elif lane in {"edit", "fresh"}:
            assert await consumer._first_send("Please", finalize=False)
            adapter.prefers_fresh_final_streaming = lambda *a, **kw: lane == "fresh"
            consumer.on_delta(text)
            consumer.finish(text)
            await consumer.run()
            assert bool(bot.edit_message_text.await_count) == (lane == "edit")
        elif lane == "empty_fallback":
            assert await consumer._send_empty_fallback_final(text) == "delivered"
        elif lane == "continuation":
            await consumer._send_fallback_final(text)
        elif lane == "chunk":
            assert await consumer._send_new_chunk(text, None, final=True)
            consumer._mark_final_delivered(record=text)
        ctx = TurnContext(source=source, session_key=key, inbound_message_id="71",
                          stream_consumer_holder=[consumer])
        result = {"final_response": text}
        await runner._run_agent_mark_streamed_delivery(result, ctx)
        assert result.get("already_sent") is True  # no resend after successful fallback
        await runner._run_agent_mark_streamed_delivery(result, ctx)

    # Assert actual Bot API destinations, not just source metadata copied into SQLite.
    calls = [call.kwargs.get("message_thread_id") for call in bot.send_message.await_args_list]
    sends = 2 if lane == "fresh" else 1
    assert calls == ([19, 19, None] if fallback else [19]) * sends
    assert len(accepted) == sends
    assert all(kwargs["chat_id"] == -100123 for _, kwargs in accepted)
    assert all(kwargs.get("message_thread_id") == (None if fallback else 19)
               for _, kwargs in accepted)
    with dl._connect() as conn:
        rows = conn.execute("SELECT state, thread_id, platform_message_id FROM delivery_obligations").fetchall()
    if fallback and lane not in {"normal", "queued", "recovery"}:
        assert rows == []
    else:
        assert rows == [("delivered", "19", None if fallback else str(accepted[-1][0]))]


@pytest.mark.asyncio
@pytest.mark.parametrize("commentary", [False, True])
@pytest.mark.parametrize("chat_id,thread_id", [("-100123", "19"), ("-100123", None),
                                              ("-100123", "20"), ("-100456", "19")])
async def test_stream_receipt_binds_consumer_destination(tmp_path, monkeypatch, commentary, chat_id, thread_id):
    monkeypatch.setattr(dl, "_db_path", lambda: tmp_path / "state.db")
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._rich_send_disabled = True
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=8123))
    bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=8123))
    bot.send_chat_action = AsyncMock()
    adapter._bot = bot
    consumer = GatewayStreamConsumer(adapter, chat_id, StreamConsumerConfig(buffer_only=True, cursor=""),
                                     metadata={"thread_id": thread_id})
    text = "Please approve this request"
    if commentary:
        consumer.on_commentary(text)
        consumer.finish()
    else:
        consumer.on_delta(text)
        consumer.finish(text)
    await consumer.run()
    bot.send_message.assert_awaited_once()
    actual = bot.send_message.await_args.kwargs
    assert actual["chat_id"] == int(chat_id)
    assert actual.get("message_thread_id") == (int(thread_id) if thread_id else None)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100123", thread_id="19")
    ctx = TurnContext(source=source, session_key="agent:main:telegram:-100123:19",
                      inbound_message_id="71", stream_consumer_holder=[consumer])
    runner = GatewayRunner.__new__(GatewayRunner)
    await runner._run_agent_mark_streamed_delivery({"final_response": text}, ctx)
    with dl._connect() as conn:
        rows = conn.execute("SELECT chat_id, thread_id, platform_message_id FROM delivery_obligations").fetchall()
    assert rows == ([("-100123", "19", "8123")] if (chat_id, thread_id) == ("-100123", "19") else [])
