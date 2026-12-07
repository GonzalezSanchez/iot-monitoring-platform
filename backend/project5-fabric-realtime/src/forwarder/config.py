import os

KAFKA_BOOTSTRAP_SERVERS = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "redpanda:9092")
TOPIC_SENSOR_EVENTS = os.getenv("TOPIC_SENSOR_EVENTS", "sensor-events")
CONSUMER_GROUP = os.getenv("CONSUMER_GROUP", "fabric-forwarder")

# Eventstream custom endpoint, see .env.example. No defaults: main.run() refuses
# to start without them.
FABRIC_BOOTSTRAP_SERVERS = os.getenv("FABRIC_BOOTSTRAP_SERVERS", "")
FABRIC_TOPIC = os.getenv("FABRIC_TOPIC", "")
FABRIC_CONNECTION_STRING = os.getenv("FABRIC_CONNECTION_STRING", "")


def missing_settings() -> list[str]:
    """Names (never values) of the required settings that are not set."""
    required = {
        "FABRIC_BOOTSTRAP_SERVERS": FABRIC_BOOTSTRAP_SERVERS,
        "FABRIC_TOPIC": FABRIC_TOPIC,
        "FABRIC_CONNECTION_STRING": FABRIC_CONNECTION_STRING,
    }
    return [name for name, value in required.items() if not value]
