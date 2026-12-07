# PRD — Project 5: Real-Time Intelligence (Microsoft Fabric)

Spec and build contract in one page.

## 1. Goal

All analytics on the platform run in batch. The KPI in [kpis.md](kpis.md) asks for an
anomaly to be detected within 30 seconds of ingestion, which batch pipelines cannot show.
Project 5 adds a real-time path next to the batch pipelines: live sensor events, enriched
with the place they come from, on a live dashboard with an alert.

## 2. Data flow

```
simulator → gateway (3b) → Redpanda `sensor-events` → forwarder
          → Eventstream → Eventhouse → Real-Time Dashboard + Activator alert
```

The forwarder only reads from the existing topic, with its own consumer group. Nothing
changes for the gateway or for the consumer that writes to DynamoDB.

## 3. Components (first version)

| Component | What it does |
|---|---|
| Forwarder (Python, `aiokafka`) | Copies events from Redpanda to the Eventstream, which accepts the Kafka protocol. Commits an offset only after a successful send. |
| Eventstream | Receives the events and routes them to the Eventhouse |
| `raw_sensor_events` | Stores each event unchanged in one `dynamic` column |
| `sensor_readings` + update policy | Splits each event into typed columns, one row per reading |
| `dim_asset` | Asset hierarchy in ISA-95 terms: site → area → room → equipment → sensor. One row per room and sensor type, joined on `room_id` + `sensor_type`, so each reading matches exactly one asset row. |
| Stored function | For a given time window: removes duplicate readings, joins `dim_asset` and calculates latency |
| Dashboard | Three tiles: current temperature per room, temperature over time, latency |
| Alert | One Activator rule: temperature above 30 °C |
| Simulator (3b, extended) | Adds temperature spikes and a mode that keeps running |

## 4. Decisions

- **At-least-once delivery.** After a crash, the forwarder may send an event twice but
  does not skip one, as long as it is back within the topic's 7-day retention.
  The stored function removes duplicates per reading (`message_id` + `sensor_type`) and
  keeps the first arrival, so a resent copy does not inflate the latency.
- **Enrichment at query time.** A change in `dim_asset` then also applies to older data.
- **Latency** is the time from `received_at` (set by the gateway) to ingestion in the
  Eventhouse. It is measured and reported; tuning it is not part of this version.

## 5. Not in the first version

CO₂ readings, forwarding the dead-letter topic, the Databricks baseline, a tool for the
AI assistant (project 4), and Terraform for the Fabric items.

## 6. Done when

- Simulator events reach the Eventhouse through the gateway, Redpanda and the forwarder.
- The 7-day retention of `sensor-events` is confirmed on the production broker.
- After a forwarder restart, the events sent in the meantime still arrive.
- An event that is sent twice counts once in the dashboard.
- A simulated temperature spike is visible on the dashboard, with its place in the
  asset hierarchy, and triggers the alert.
- The measured latency is documented next to the 30-second KPI.
- The Fabric items and KQL scripts are in Git.
- The forwarder has tests with at least 80% coverage, and CI is green.
