"""Idempotent writes to the shared prod-SensorEvents / prod-RoomStatus tables.

boto3 is synchronous — the consumer loop calls these via asyncio.to_thread.

The RoomStatus refresh is deliberately mechanical (current sensor values +
last_update, create-if-missing): anomaly detection and room status calculation
are project 1b's business logic and are not duplicated here.
"""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Dict, List

import boto3
from botocore.exceptions import ClientError

from consumer import config

# current_state field per sensor type, mirroring the 1b RoomState model
_STATE_CASTS = {
    "temperature": lambda v: Decimal(str(v)),
    "humidity": lambda v: Decimal(str(v)),
    "occupancy": lambda v: int(v),
    "motion": lambda v: bool(v),
}


def _dynamodb() -> Any:
    return boto3.resource("dynamodb", region_name=config.AWS_REGION)


def write_events(items: List[Dict[str, Any]]) -> None:
    """put_item per item — (room_id, timestamp) keys are deterministic, so
    redelivery overwrites the same items instead of duplicating them."""
    table = _dynamodb().Table(config.SENSOR_EVENTS_TABLE)
    for item in items:
        table.put_item(Item=item)


def utc_fixed(timestamp: str) -> str:
    """ISO timestamp → fixed-width UTC string (always microseconds, +00:00).

    Fixed width makes string order equal time order, which the conditional
    update in refresh_room relies on. Without it, "...:00+00:00" vs
    "...:00.000001+00:00", "Z" vs "+00:00", or a "+02:00" offset would compare
    wrongly. Naive timestamps are taken as UTC.
    """
    dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def refresh_room(items: List[Dict[str, Any]]) -> bool:
    """Update the room's current_state and last_update from the normalised items.

    Never a read-modify-write of the whole item, so fields other writers own
    (project 1b's status and alert_count_24h) are never overwritten:

    1. new room — one conditional put creates it complete, so a reader never
       sees a room without last_update;
    2. existing room — a targeted update of the sensor values and last_update,
       only when the readings are newer than the stored last_update, so a
       redelivered or late message cannot roll the room back.

    Returns False when the readings were older and therefore skipped (they are
    still stored in SensorEvents; only the "current" view ignores them).
    """
    room_id = items[0]["room_id"]
    last_update = max(utc_fixed(item["timestamp"]) for item in items)
    state = {
        item["sensor_type"]: _STATE_CASTS[item["sensor_type"]](item["value"]) for item in items
    }
    table = _dynamodb().Table(config.ROOM_STATUS_TABLE)

    try:
        table.put_item(
            Item={
                "room_id": room_id,
                "name": f"Room {room_id}",
                "status": "active",
                "current_state": state,
                "alert_count_24h": 0,
                "last_update": last_update,
            },
            ConditionExpression="attribute_not_exists(room_id)",
        )
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise

    names: Dict[str, str] = {}
    values: Dict[str, Any] = {":t": last_update}
    assignments = ["last_update = :t"]
    for i, (sensor_type, value) in enumerate(state.items()):
        names[f"#s{i}"] = sensor_type
        values[f":v{i}"] = value
        assignments.append(f"current_state.#s{i} = :v{i}")
    try:
        table.update_item(
            Key={"room_id": room_id},
            UpdateExpression="SET " + ", ".join(assignments),
            ConditionExpression="attribute_not_exists(last_update) OR last_update < :t",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise
    return True
