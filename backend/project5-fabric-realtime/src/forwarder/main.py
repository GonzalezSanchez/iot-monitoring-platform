"""Forwarder — copies `sensor-events` from Redpanda to a Fabric Eventstream.

Both sides speak the Kafka protocol. Messages are forwarded unchanged; parsing
happens in the Eventhouse.

Delivery is at-least-once: an offset is committed only after Fabric has
acknowledged the message. After a crash a message can arrive twice (the KQL
function removes duplicates), but none is skipped. While Fabric is unreachable,
the forwarder keeps retrying the same message and the rest waits in Redpanda.
"""

import asyncio
import logging
import signal
import ssl
from contextlib import suppress

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, ConsumerRecord, TopicPartition
from aiokafka.errors import CommitFailedError, KafkaError

from forwarder import config

logger = logging.getLogger("forwarder")

RETRY_INITIAL_SECONDS = 1.0
RETRY_MAX_SECONDS = 60.0


async def send_with_retry(
    producer: AIOKafkaProducer, record: ConsumerRecord, stop: asyncio.Event
) -> bool:
    """Send one record and wait for the acknowledgement, with exponential backoff.

    Returns False only when the forwarder is stopped before the record was
    acknowledged; the caller must then not commit it.
    """
    delay = RETRY_INITIAL_SECONDS
    while not stop.is_set():
        try:
            await producer.send_and_wait(config.FABRIC_TOPIC, record.value, key=record.key)
            return True
        except (KafkaError, OSError) as exc:
            logger.warning(
                "send of offset %d failed, retrying in %.0fs: %r", record.offset, delay, exc
            )
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=delay)
        delay = min(delay * 2, RETRY_MAX_SECONDS)
    return False


async def forward_batch(
    consumer: AIOKafkaConsumer, producer: AIOKafkaProducer, stop: asyncio.Event
) -> int:
    """Fetch one batch, forward it in order and commit what was acknowledged."""
    batches = await consumer.getmany(timeout_ms=1000)
    acknowledged: dict[TopicPartition, int] = {}
    count = 0
    for tp, records in batches.items():
        for record in records:
            if not await send_with_retry(producer, record, stop):
                break
            acknowledged[tp] = record.offset + 1
            count += 1
    if acknowledged:
        try:
            await consumer.commit(acknowledged)
        except CommitFailedError:
            # e.g. a long retry outlived max_poll_interval_ms and the group rebalanced
            logger.warning("offset commit failed after a rebalance; records will be sent again")
        logger.info("forwarded %d event(s)", count)
    return count


async def run() -> None:
    missing = config.missing_settings()
    if missing:
        raise SystemExit(f"missing settings: {', '.join(missing)}")

    consumer = AIOKafkaConsumer(
        config.TOPIC_SENSOR_EVENTS,
        bootstrap_servers=config.KAFKA_BOOTSTRAP_SERVERS,
        group_id=config.CONSUMER_GROUP,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )
    producer = AIOKafkaProducer(
        bootstrap_servers=config.FABRIC_BOOTSTRAP_SERVERS,
        security_protocol="SASL_SSL",
        sasl_mechanism="PLAIN",
        # Literal user name: the endpoint reads the credentials from the password.
        sasl_plain_username="$ConnectionString",
        sasl_plain_password=config.FABRIC_CONNECTION_STRING,
        ssl_context=ssl.create_default_context(),
        acks="all",
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    try:
        await producer.start()
        await consumer.start()
        logger.info("forwarding %s as group %s", config.TOPIC_SENSOR_EVENTS, config.CONSUMER_GROUP)
        while not stop.is_set():
            await forward_batch(consumer, producer, stop)
    finally:
        await consumer.stop()
        await producer.stop()
        logger.info("forwarder stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    asyncio.run(run())
