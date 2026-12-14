# Project 5 — Real-Time Intelligence (Microsoft Fabric)

A real-time path next to the batch pipelines of projects 2a, 2b and 2c. Sensor
events from the [project 3b gateway](../project3b-iot-gateway/) are streamed to
Microsoft Fabric, linked to the place they come from, and shown on a dashboard.

**Status:** first version. It works end to end with simulated devices, started
locally on demand. It is not part of the production deployment.

Spec: [docs/project5-prd.md](../../docs/project5-prd.md)

![Real-Time Dashboard: temperature per room](../../docs/screenshots/project5/project5-temperature-per-room.png)

## Architecture

```
simulate_device.py (3 devices)
        ▼
Gateway (project 3b) ──► Redpanda, topic sensor-events
                                │
                                ▼
                         Forwarder (Python, aiokafka)
                                │  Kafka protocol over TLS
- - - - - - - - - - - - - - - - ┼ - - - - - - - - - - Microsoft Fabric - -
                                ▼
                         Eventstream
                                ▼
Eventhouse:  raw_sensor_events      one JSON event per row, unchanged
                    │  update policy
                    ▼
             sensor_readings        one row per reading, typed columns
                    │
                    ▼
             enriched_readings()  ◄── dim_asset (site, area, room, equipment)
                    ▼
             Real-Time Dashboard
```

The forwarder reads the existing topic with its own consumer group, so nothing
changes for the gateway or for the project 3b consumer.

## Design decisions

- **No event is skipped.** The forwarder commits an offset only after Fabric has
  acknowledged the event. If Fabric is unreachable, it retries with increasing
  waits while new events stay in Redpanda.
- **Duplicates are removed in the query.** After a crash an event can be sent
  twice (at-least-once delivery). `enriched_readings()` keeps the first arrival
  of each `message_id` and `sensor_type`.
- **Raw events are stored unchanged.** The whole event lands in one `dynamic`
  column, so an extra or changed field does not break ingestion.
- **Context is added at query time.** `dim_asset` maps each room to a site, area
  and equipment, based on the ISA-95 equipment hierarchy. A correction in this
  table also applies to older readings.

## Result

In a local run on 8 December 2026, Fabric acknowledged all 480 simulated events
and the forwarder finished with no consumer lag. Latency over the full chain has
not been measured yet.

## Run locally

Requires Docker and the Fabric items from
[infrastructure/README.md](infrastructure/README.md). Put the endpoint settings in
a file outside the repository, see [`.env.example`](.env.example).

```bash
cd backend/project5-fabric-realtime

export FABRIC_ENV_FILE=/path/to/project5-fabric.env
docker compose -f docker/docker-compose.yml up -d --build

# 3 devices for 10 minutes
python ../project3b-iot-gateway/scripts/simulate_device.py --devices 3 --duration 600

docker compose -f docker/docker-compose.yml down -v
```

The stack uses a local DynamoDB and does not touch any AWS table.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
mypy src
```

The 8 tests cover the forwarder: commit order, retries, shutdown during an outage,
and missing settings. They need no Fabric or Kafka connection.

## Project structure

```
project5-fabric-realtime/
├── src/forwarder/      # Redpanda → Eventstream
├── tests/
├── kql/                # tables, update policy, query function, check queries
├── fabric/             # Fabric items, synced by the workspace's Git integration
├── scripts/            # send_test_event.py (connectivity check)
├── docker/             # local compose stack
└── infrastructure/     # setup and removal of the Fabric items
```

## Next steps

- Alert when a room is above 30 °C, with temperature spikes in the simulator
- More dashboard tiles: current temperature per room and latency
- Latency measurement over the full chain, compared with the
  [30-second KPI](../../docs/kpis.md)
