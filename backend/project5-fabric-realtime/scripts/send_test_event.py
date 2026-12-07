"""Send one test event to the Fabric Eventstream custom endpoint (Kafka protocol).

Connectivity check: the event has the same shape as the messages the project 3b
gateway writes to `sensor-events`. Settings come from the environment:

    set -a; . /path/to/project5-fabric.env; set +a
    python scripts/send_test_event.py
"""

import asyncio
import json
import os
import ssl
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from aiokafka import AIOKafkaProducer


def build_event() -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "message_id": str(uuid.uuid4()),
        "device_id": "connectivity-test-000",
        "device_type": "temperature_sensor",
        "location": "room-sim-0",
        "payload": {"temperature": 21.5, "humidity": 48},
        "timestamp": now.isoformat(),
        "received_at": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    }


async def main() -> None:
    event = build_event()
    producer = AIOKafkaProducer(
        bootstrap_servers=os.environ["FABRIC_BOOTSTRAP_SERVERS"],
        security_protocol="SASL_SSL",
        sasl_mechanism="PLAIN",
        # Literal user name: the endpoint reads the credentials from the password.
        sasl_plain_username="$ConnectionString",
        sasl_plain_password=os.environ["FABRIC_CONNECTION_STRING"],
        ssl_context=ssl.create_default_context(),
        acks="all",
    )
    await producer.start()
    try:
        started = time.monotonic()
        result = await producer.send_and_wait(
            os.environ["FABRIC_TOPIC"],
            json.dumps(event).encode(),
            key=event["device_id"].encode(),
        )
        elapsed_ms = (time.monotonic() - started) * 1000
    finally:
        await producer.stop()
    print(
        f"acknowledged: partition={result.partition} offset={result.offset} in {elapsed_ms:.0f} ms"
    )
    print(json.dumps(event, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
