# Project 5 — Infrastructure

Microsoft Fabric items for the real-time path. They are created by hand in the Fabric
portal; the definitions in [`fabric/`](../fabric/) come from the workspace's Git
integration.

| Item | Name | Purpose |
|------|------|---------|
| Workspace | `p5-iot-realtime-intelligence` | Holds all items below |
| Eventstream | `p5-iot-sensor-stream` | Receives events on a Kafka-compatible custom endpoint |
| Eventhouse + KQL database | `p5-iot-eventhouse` | Stores and queries the events |
| Real-Time Dashboard | `p5-iot-dashboard` | Shows the temperature per room |

## Deploy

1. Create the workspace on a Fabric capacity (a trial capacity works), with an
   Eventhouse and an Eventstream.
2. Run the KQL scripts in the KQL database, in this order and before sending events:

   | Script | Creates |
   |--------|---------|
   | [`01_raw_sensor_events.kql`](../kql/01_raw_sensor_events.kql) | Landing table, JSON mapping and ingestion policies |
   | [`02_dim_asset.kql`](../kql/02_dim_asset.kql) | Asset table: site, area, room and equipment |
   | [`03_sensor_readings.kql`](../kql/03_sensor_readings.kql) | Readings table, parse function and update policy. Run its three commands one by one. |
   | [`04_enriched_readings.kql`](../kql/04_enriched_readings.kql) | Query function that removes duplicates and adds the asset context |

3. In the Eventstream, add a custom endpoint as the source, and the Eventhouse as the
   destination: direct ingestion, table `raw_sensor_events`, mapping
   `raw_sensor_events_mapping`.
4. Store the endpoint settings in a file outside the repository, see
   [`.env.example`](../.env.example). Never commit the real values.
5. Create the dashboard with the KQL database as its data source, and add a time chart
   tile with this query:

   ```kusto
   enriched_readings(1h)
   | where sensor_type == "temperature"
   | summarize temperature = avg(value) by bin(received_at, 10s), room
   | render timechart
   ```

## Verify

1. Send one event with [`send_test_event.py`](../scripts/send_test_event.py).
2. [`check_ingestion_latency.kql`](../kql/check_ingestion_latency.kql) shows the raw event.
3. [`check_enriched_readings.kql`](../kql/check_enriched_readings.kql) shows its two
   readings, with the room and equipment filled in.

## Destroy

1. Stop the forwarder.
2. Delete the workspace. Fabric keeps a deleted workspace for 7 days by default, so it
   can still be restored in that period. After that, all items and data are gone.
3. A paid capacity is a separate Azure resource. Pause or delete it in Azure as well,
   otherwise it keeps costing money.
