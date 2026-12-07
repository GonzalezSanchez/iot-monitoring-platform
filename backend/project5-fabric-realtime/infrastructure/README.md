# Project 5 — Infrastructure

Microsoft Fabric items for the real-time path:

| Item | Name | Purpose |
|------|------|---------|
| Workspace | `p5-iot-realtime-intelligence` | Holds all items below |
| Eventstream | `p5-iot-sensor-stream` | Receives events on a Kafka-compatible custom endpoint |
| Eventhouse + KQL database | `p5-iot-eventhouse` | Stores and queries the events |

## Deploy

1. Create the items above on a Fabric capacity and add a custom endpoint as the
   Eventstream source.
2. Provide the endpoint settings as environment variables, see
   [`.env.example`](../.env.example). Never commit the real values.
3. Run [`01_raw_sensor_events.kql`](../kql/01_raw_sensor_events.kql) in the KQL database.
4. Add the Eventhouse as an Eventstream destination (direct ingestion) with the table
   `raw_sensor_events` and the mapping `raw_sensor_events_mapping`.

Verify with [`send_test_event.py`](../scripts/send_test_event.py) and
[`check_ingestion_latency.kql`](../kql/check_ingestion_latency.kql).

## Destroy

Delete the workspace; this removes all items and data. A paid capacity is a separate
Azure resource and must be paused or deleted there.
