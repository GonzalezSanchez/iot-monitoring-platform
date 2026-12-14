"""Forwarder tests: forward unchanged, commit only what Fabric acknowledged."""

import asyncio
import signal
from types import SimpleNamespace

import pytest
from aiokafka import TopicPartition
from aiokafka.errors import CommitFailedError, KafkaConnectionError
from forwarder import config, main

TP = TopicPartition("sensor-events", 0)


def record(offset: int) -> SimpleNamespace:
    return SimpleNamespace(offset=offset, key=b"sensor-001", value=b'{"n": %d}' % offset)


class FakeConsumer:
    def __init__(self, records, log, commit_error=None):
        self.batches = [{TP: records}] if records else []
        self.log = log
        self.commit_error = commit_error
        self.stopped = False

    async def start(self):
        pass

    async def stop(self):
        self.stopped = True

    async def getmany(self, timeout_ms):
        await asyncio.sleep(0)
        return self.batches.pop(0) if self.batches else {}

    async def commit(self, offsets):
        self.log.append(("commit", offsets))
        if self.commit_error:
            raise self.commit_error


class FakeProducer:
    """Fails the first `failures` sends; `on_send` runs before every send."""

    def __init__(self, log, failures=0, on_send=None):
        self.log = log
        self.failures = failures
        self.on_send = on_send
        self.stopped = False

    async def start(self):
        pass

    async def stop(self):
        self.stopped = True

    async def send_and_wait(self, topic, value, key=None):
        if self.on_send:
            self.on_send(value)
        if self.failures:
            self.failures -= 1
            self.log.append(("failed", value))
            raise KafkaConnectionError("Fabric unreachable")
        self.log.append(("sent", topic, key, value))


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setattr(config, "FABRIC_BOOTSTRAP_SERVERS", "fabric.example:9093")
    monkeypatch.setattr(config, "FABRIC_TOPIC", "fabric-topic")
    monkeypatch.setattr(config, "FABRIC_CONNECTION_STRING", "not-a-real-secret")
    monkeypatch.setattr(main, "RETRY_INITIAL_SECONDS", 0.001)


async def test_forwards_unchanged_and_commits_after_the_last_send():
    log = []
    count = await main.forward_batch(
        FakeConsumer([record(5), record(6)], log), FakeProducer(log), asyncio.Event()
    )
    assert count == 2
    assert log == [
        ("sent", "fabric-topic", b"sensor-001", b'{"n": 5}'),
        ("sent", "fabric-topic", b"sensor-001", b'{"n": 6}'),
        ("commit", {TP: 7}),
    ]


async def test_failed_send_is_retried_before_the_next_record():
    log = []
    await main.forward_batch(
        FakeConsumer([record(5), record(6)], log), FakeProducer(log, failures=2), asyncio.Event()
    )
    assert [entry[0] for entry in log] == ["failed", "failed", "sent", "sent", "commit"]
    assert log[2][3] == b'{"n": 5}'


async def test_stop_during_an_outage_commits_only_acknowledged_records():
    log = []
    stop = asyncio.Event()
    producer = FakeProducer(log)

    def fail_second(value):
        if value == b'{"n": 6}':
            producer.failures = 1
            stop.set()

    producer.on_send = fail_second
    count = await main.forward_batch(
        FakeConsumer([record(5), record(6), record(7)], log), producer, stop
    )
    assert count == 1
    assert log[-1] == ("commit", {TP: 6})


async def test_nothing_is_committed_when_nothing_was_acknowledged():
    log = []
    stop = asyncio.Event()
    producer = FakeProducer(log, failures=1, on_send=lambda _: stop.set())
    assert await main.forward_batch(FakeConsumer([record(5)], log), producer, stop) == 0
    assert log == [("failed", b'{"n": 5}')]


async def test_empty_batch_does_not_commit():
    log = []
    assert await main.forward_batch(FakeConsumer([], log), FakeProducer(log), asyncio.Event()) == 0
    assert log == []


async def test_failed_commit_after_a_rebalance_does_not_crash():
    log = []
    consumer = FakeConsumer([record(5)], log, commit_error=CommitFailedError())
    assert await main.forward_batch(consumer, FakeProducer(log), asyncio.Event()) == 1


async def test_run_refuses_to_start_without_settings(monkeypatch):
    monkeypatch.setattr(config, "FABRIC_CONNECTION_STRING", "")
    with pytest.raises(SystemExit, match="FABRIC_CONNECTION_STRING"):
        await main.run()


async def test_run_forwards_until_sigterm_and_closes_both_clients(monkeypatch):
    log = []
    consumer = FakeConsumer([record(5)], log)
    producer = FakeProducer(log, on_send=lambda _: signal.raise_signal(signal.SIGTERM))
    created = {}

    def make_consumer(*topics, **kwargs):
        created["consumer"] = kwargs
        return consumer

    def make_producer(**kwargs):
        created["producer"] = kwargs
        return producer

    monkeypatch.setattr(main, "AIOKafkaConsumer", make_consumer)
    monkeypatch.setattr(main, "AIOKafkaProducer", make_producer)

    await asyncio.wait_for(main.run(), timeout=5)

    assert log[-1] == ("commit", {TP: 6})
    assert consumer.stopped and producer.stopped
    assert created["consumer"]["enable_auto_commit"] is False
    assert created["consumer"]["group_id"] == "fabric-forwarder"
    assert created["producer"]["acks"] == "all"
    assert created["producer"]["security_protocol"] == "SASL_SSL"
