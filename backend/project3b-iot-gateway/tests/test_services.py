"""Service-layer units that need no HTTP: producer reconnect, offline status,
and the conditional touch that protects suspensions."""

from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from gateway import config, main, repository, services
from gateway.rate_limiter import RateLimiter


def _device(status="online", last_seen="2026-12-04T10:00:00Z"):
    return {"status": status, "last_seen": last_seen}


NOW = datetime(2026, 12, 4, 10, 10, 0, tzinfo=UTC)  # 10 minutes after last_seen


def test_effective_status_online_device_goes_offline_after_threshold():
    assert services.effective_status(_device(), now=NOW) == "offline"


def test_effective_status_recently_seen_device_stays_online():
    assert services.effective_status(_device(last_seen="2026-12-04T10:09:00Z"), now=NOW) == "online"


@pytest.mark.parametrize("status", ["registered", "suspended"])
def test_effective_status_leaves_other_statuses_alone(status):
    assert services.effective_status(_device(status=status), now=NOW) == status


def test_effective_status_without_last_seen():
    assert services.effective_status(_device(last_seen=None), now=NOW) == "online"


def test_effective_status_tolerates_unexpected_last_seen_format():
    assert services.effective_status(_device(last_seen="yesterday"), now=NOW) == "online"


async def test_connect_producer_retries_until_kafka_is_up(monkeypatch):
    calls = {"start": 0}

    async def flaky_start(self):
        calls["start"] += 1
        if calls["start"] < 3:
            raise ConnectionError("broker still booting")

    async def noop_stop(self):
        pass

    monkeypatch.setattr("aiokafka.AIOKafkaProducer.start", flaky_start)
    monkeypatch.setattr("aiokafka.AIOKafkaProducer.stop", noop_stop)
    monkeypatch.setattr(config, "KAFKA_RECONNECT_SECONDS", 0)

    service = services.GatewayService(RateLimiter(60, {}))
    await main.connect_producer(service)

    assert calls["start"] == 3
    assert service.producer is not None


def test_touch_never_overwrites_a_suspension():
    with mock_aws():
        table = boto3.resource("dynamodb", region_name=config.AWS_REGION).create_table(
            TableName=config.DEVICES_TABLE,
            KeySchema=[{"AttributeName": "device_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "device_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        repository.create_device("sensor-001", "temperature_sensor", "hash", {})
        assert repository.touch_device("sensor-001") is True

        table.update_item(
            Key={"device_id": "sensor-001"},
            UpdateExpression="SET #s = :s",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": "suspended"},
        )
        assert repository.touch_device("sensor-001") is False
        assert table.get_item(Key={"device_id": "sensor-001"})["Item"]["status"] == "suspended"
        assert repository.touch_device("does-not-exist") is False
