"""Receipt persistence for finals that bypass the normal send/ledger bracket."""
from __future__ import annotations

import asyncio
import logging

from gateway.config import Platform
from gateway import delivery_ledger as ledger

logger = logging.getLogger(__name__)


async def record_stream_receipt(turn_ctx, content: str) -> None:
    """Keep a confirmed Telegram final's provider id, not a draft/preview or arbitrary last chunk.

    Delivery suppression has legacy paths that trust a flag; receipt evidence is stricter.
    Match either an ACKed commentary (Codex finals use this path) or the current unsplit final.
    The ledger is process-home scoped, just like normal and queued final sends.
    """
    source = turn_ctx.source
    if source.platform != Platform.TELEGRAM or not turn_ctx.session_key or not content:
        return
    consumer = turn_ctx.stream_consumer_holder[0]
    if consumer is None:
        return
    display_payload = getattr(consumer, "_display_payload", None)
    if not callable(display_payload):
        return  # legacy/custom consumers without payload provenance stay unverified
    target = display_payload(content)
    receipt = ledger.telegram_receipt_id(
        getattr(consumer, "_delivered_commentary_message_ids", {}).get(target))
    if receipt is None:
        if (getattr(consumer, "_turn_split_delivery", False)
                or not consumer.final_content_delivered
                or getattr(consumer, "_delivered_final_text", None) != target):
            return
        receipt = ledger.telegram_receipt_id(consumer.message_id)
    if receipt is None:
        return
    try:
        if await asyncio.to_thread(ledger.ledger_enabled):
            await asyncio.to_thread(
                ledger.record_streamed_delivery, session_key=turn_ctx.session_key,
                message_ref=str(turn_ctx.inbound_message_id or ""), chat_id=source.chat_id,
                thread_id=source.thread_id, content=content, platform_message_id=receipt,
                adapter_profile=getattr(consumer.adapter, "_owner_profile", None))
    except Exception:
        logger.warning("Could not persist Telegram streamed-final receipt", exc_info=True)
