#!/bin/sh
# Idempotent Kafka/Redpanda topic init for project 3b.
#
# sensor-events and sensor-events.dlq were previously created by hand on the
# broker, so their config (partitions, retention) existed only in the broker's
# volume, not in this repo. This creates them if missing, with explicit
# config matching what was already running in production (see README
# "Topics"). Partition count especially must not drift silently: it decides
# how the message key (device_id) hashes to a partition, and so the delivery
# order per device.
set -eu

BROKERS="${KAFKA_BOOTSTRAP_SERVERS:-redpanda:9092}"
PARTITIONS=1
RETENTION_MS=604800000

for topic in sensor-events sensor-events.dlq; do
  if rpk topic describe "$topic" -X "brokers=${BROKERS}" >/dev/null 2>&1; then
    echo "Topic '${topic}' already exists, leaving as-is."
  else
    echo "Creating topic '${topic}' (partitions=${PARTITIONS}, retention.ms=${RETENTION_MS})..."
    rpk topic create "$topic" \
      --partitions "$PARTITIONS" \
      --replicas 1 \
      -c retention.ms="$RETENTION_MS" \
      -X "brokers=${BROKERS}"
  fi
done
