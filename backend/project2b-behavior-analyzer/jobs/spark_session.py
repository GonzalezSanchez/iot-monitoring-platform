"""Shared SparkSession config for observability — event logging for the Spark History Server."""

import os

from pyspark.sql import SparkSession


def with_event_log(builder: SparkSession.Builder) -> SparkSession.Builder:
    """Enable Spark event logging if SPARK_EVENT_LOG_DIR is set; no-op otherwise.

    Mirrors metrics.init_meter's env-var-gated pattern: event logs only matter
    where a History Server is reading them (production), not in local dev/CI.
    """
    log_dir = os.environ.get("SPARK_EVENT_LOG_DIR", "")
    if not log_dir:
        return builder

    # Spark's RollingEventLogFilesWriter requires the dir to already exist —
    # it won't create it. "file:" is the only scheme we use here, so stripping
    # it always yields a local path this process can mkdir itself.
    os.makedirs(log_dir.removeprefix("file:"), exist_ok=True)

    return builder.config("spark.eventLog.enabled", "true").config("spark.eventLog.dir", log_dir)
