"""Consumer service — normalises gateway messages to the shared data contract.

Reads `sensor-events` in consumer group `gateway-normalizer`, writes the shared
prod-SensorEvents items + refreshes prod-RoomStatus, and produces anything that
fails normalisation to the DLQ topic with the original message and the reason
attached (never dropped, never half-written).

Offsets are committed manually after a message is either written or DLQ'd —
at-least-once delivery; the deterministic keys in normalizer.py make the
redelivery case idempotent.

Infrastructure failures (DynamoDB throttling, network, permissions, broker)
are not the message's fault, so they never go to the DLQ: the message is
retried with exponential backoff until it succeeds or the consumer is stopped.
The loop pauses on that message instead of crash-looping the container, and
nothing is committed past it. Any other failure is permanent for that message
(a poison pill) and goes to the DLQ, so it cannot block the partition.
"""

import asyncio
import json
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.errors import CommitFailedError, KafkaError
from botocore.exceptions import BotoCoreError, ClientError

from consumer import config, normalizer, writer

logger = logging.getLogger("consumer")

DlqSend = Callable[[bytes], Awaitable[None]]

RETRY_INITIAL_SECONDS = 1.0
RETRY_MAX_SECONDS = 60.0


async def handle_message(raw: bytes, dlq_send: DlqSend) -> str:
    """Process one raw Kafka record. Returns 'written' or 'dlq' (for logging/tests)."""
    try:
        event = json.loads(raw)
        if not isinstance(event, dict):
            raise normalizer.NormalizationError("malformed: not a JSON object")
        items = normalizer.normalize(event)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        await dlq_send(_dlq_record(raw, f"malformed: invalid JSON ({exc})"))
        return "dlq"
    except normalizer.NormalizationError as exc:
        await dlq_send(_dlq_record(raw, str(exc)))
        return "dlq"

    await asyncio.to_thread(writer.write_events, items)
    if not await asyncio.to_thread(writer.refresh_room, items):
        logger.info(
            "room %s already has newer state; current_state left as is", items[0]["room_id"]
        )
    return "written"


# DynamoDB error codes that will fail again for the same item
_PERMANENT_CLIENT_ERRORS = {"ValidationException", "SerializationException"}


def is_transient(exc: BaseException) -> bool:
    """True for infrastructure failures worth retrying, False for poison pills."""
    if isinstance(exc, ClientError):
        return exc.response["Error"]["Code"] not in _PERMANENT_CLIENT_ERRORS
    return isinstance(exc, (BotoCoreError, KafkaError, OSError))


async def handle_with_retry(raw: bytes, dlq_send: DlqSend, stop: asyncio.Event) -> str | None:
    """handle_message, with transient failures retried (exponential backoff)
    and permanent ones sent to the DLQ.

    Returns None only when the consumer is stopped before the message was
    handled; the caller must then not commit it.
    """
    delay = RETRY_INITIAL_SECONDS
    attempt = 0
    while not stop.is_set():
        attempt += 1
        try:
            return await handle_message(raw, dlq_send)
        except Exception as exc:
            if is_transient(exc):
                logger.exception(
                    "transient failure (attempt %d), retrying in %.0fs", attempt, delay
                )
            else:
                logger.exception("permanent failure, sending message to the DLQ")
                try:
                    await dlq_send(_dlq_record(raw, f"write failed: {exc!r}"))
                    return "dlq"
                except Exception:
                    logger.exception("DLQ send failed (attempt %d), retrying", attempt)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=delay)
        delay = min(delay * 2, RETRY_MAX_SECONDS)
    return None


def _dlq_record(raw: bytes, error: str) -> bytes:
    return json.dumps(
        {
            "error": error,
            "original": raw.decode(errors="replace"),
            "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "consumer_group": config.CONSUMER_GROUP,
        }
    ).encode()


async def run() -> None:
    consumer = AIOKafkaConsumer(
        config.TOPIC_SENSOR_EVENTS,
        bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS,
        group_id=config.CONSUMER_GROUP,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )
    producer = AIOKafkaProducer(bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS)
    await consumer.start()
    await producer.start()
    logger.info(
        "consuming %s as group %s (DLQ: %s)",
        config.TOPIC_SENSOR_EVENTS,
        config.CONSUMER_GROUP,
        config.TOPIC_DLQ,
    )

    async def dlq_send(record: bytes) -> None:
        await producer.send_and_wait(config.TOPIC_DLQ, record)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    try:
        while not stop.is_set():
            batches = await consumer.getmany(timeout_ms=1000)
            # Commit exactly what was handled, per partition. Stopped mid-batch,
            # the rest is redelivered on restart (idempotent writes make that safe).
            handled: dict[TopicPartition, int] = {}
            for tp, records in batches.items():
                for record in records:
                    outcome = await handle_with_retry(record.value, dlq_send, stop)
                    if outcome is None:
                        break
                    handled[tp] = record.offset + 1
                    logger.info(
                        "offset %d: %s (key=%s)",
                        record.offset,
                        outcome,
                        (record.key or b"").decode(errors="replace"),
                    )
                if stop.is_set():
                    break
            if handled:
                try:
                    await consumer.commit(handled)
                except CommitFailedError:
                    # e.g. a long retry outlived max_poll_interval_ms and the group
                    # rebalanced; the records are redelivered and rewritten idempotently
                    logger.warning(
                        "offset commit failed after a rebalance; records will be redelivered"
                    )
    finally:
        await consumer.stop()
        await producer.stop()
        logger.info("consumer stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(run())
