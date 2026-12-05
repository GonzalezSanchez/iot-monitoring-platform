import json
import os
import sys
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from jobs.analyze import (
    OCCUPANCY_ANOMALY_THRESHOLD,
    SLOPE_THRESHOLD,
    build_trend_pattern_rows,
    compute_hourly_occupancy,
    compute_temperature_trends,
    detect_occupancy_anomalies,
    detect_temperature_anomalies,
    main,
)


@pytest.fixture(scope="module")
def spark():
    from pyspark.sql import SparkSession

    return (
        SparkSession.builder.appName("test-analyze")
        .master("local[1]")
        .config("spark.sql.session.timeZone", "UTC")
        .getOrCreate()
    )


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


def _ts(day: int, hour: int) -> datetime:
    """Return a fixed Monday (2026-01-19) + offset for varied days/hours."""
    return datetime(2026, 1, 19 + day, hour, 0, 0, tzinfo=UTC)


def _make_df(spark, rows: list[dict]):
    """Build a processed_sensor_data DataFrame from dicts."""
    from pyspark.sql.types import (
        BooleanType,
        DoubleType,
        StringType,
        StructField,
        StructType,
        TimestampType,
    )

    schema = StructType(
        [
            StructField("event_id", StringType(), False),
            StructField("device_id", StringType(), False),
            StructField("room_id", StringType(), False),
            StructField("ts", TimestampType(), False),
            StructField("temperature_c", DoubleType(), True),
            StructField("humidity_pct", DoubleType(), True),
            StructField("motion", BooleanType(), True),
            StructField("occupancy", BooleanType(), True),
        ]
    )
    data = [
        (
            r.get("event_id", f"evt-{i:03d}"),
            r.get("device_id", "dev-001"),
            r.get("room_id", "room-a"),
            r["ts"],
            r.get("temperature_c", 20.0),
            r.get("humidity_pct", 50.0),
            r.get("motion", False),
            r.get("occupancy", False),
        )
        for i, r in enumerate(rows)
    ]
    return spark.createDataFrame(data, schema=schema)


# ──────────────────────────────────────────────────────────────────────────────
# compute_hourly_occupancy
# ──────────────────────────────────────────────────────────────────────────────


class TestComputeHourlyOccupancy:
    def test_occupied_hour_rate_is_1(self, spark):
        df = _make_df(
            spark,
            [
                {"ts": _ts(0, 9), "occupancy": True},
                {"ts": _ts(0, 9), "occupancy": True, "event_id": "evt-002"},
            ],
        )
        result = compute_hourly_occupancy(df)
        row = result.filter(result.hour == 9).collect()[0]
        assert row.occupancy_rate == 1.0

    def test_unoccupied_hour_rate_is_0(self, spark):
        df = _make_df(spark, [{"ts": _ts(0, 2), "occupancy": False}])
        result = compute_hourly_occupancy(df)
        row = result.filter(result.hour == 2).collect()[0]
        assert row.occupancy_rate == 0.0

    def test_partial_occupancy(self, spark):
        df = _make_df(
            spark,
            [
                {"ts": _ts(0, 10), "occupancy": True},
                {"ts": _ts(0, 10), "occupancy": True, "event_id": "evt-002"},
                {"ts": _ts(0, 10), "occupancy": False, "event_id": "evt-003"},
                {"ts": _ts(0, 10), "occupancy": False, "event_id": "evt-004"},
            ],
        )
        result = compute_hourly_occupancy(df)
        row = result.filter(result.hour == 10).collect()[0]
        assert row.occupancy_rate == pytest.approx(0.5)

    def test_groups_by_room(self, spark):
        df = _make_df(
            spark,
            [
                {"room_id": "room-a", "ts": _ts(0, 9), "occupancy": True},
                {"room_id": "room-b", "ts": _ts(0, 9), "occupancy": False, "event_id": "evt-002"},
            ],
        )
        result = compute_hourly_occupancy(df)
        room_a_rate = result.filter(result.room_id == "room-a").collect()[0].occupancy_rate
        room_b_rate = result.filter(result.room_id == "room-b").collect()[0].occupancy_rate
        assert room_a_rate == 1.0
        assert room_b_rate == 0.0


# ──────────────────────────────────────────────────────────────────────────────
# compute_temperature_trends + build_trend_pattern_rows
# ──────────────────────────────────────────────────────────────────────────────


class TestComputeTemperatureTrends:
    def test_rising_slope_is_positive(self, spark):
        df = _make_df(
            spark,
            [{"ts": _ts(i, 0), "temperature_c": float(20 + 2 * i)} for i in range(5)],
        )
        result = compute_temperature_trends(df)
        row = result.collect()[0]
        assert row.slope > 0

    def test_falling_slope_is_negative(self, spark):
        df = _make_df(
            spark,
            [{"ts": _ts(i, 0), "temperature_c": float(20 - 2 * i)} for i in range(5)],
        )
        result = compute_temperature_trends(df)
        row = result.collect()[0]
        assert row.slope < 0


class TestBuildTrendPatternRows:
    def _rising_trend_df(self, spark):
        # 2°C/day >> SLOPE_THRESHOLD (1°C/day) → clearly 'rising'
        df = _make_df(
            spark,
            [{"ts": _ts(i, 0), "temperature_c": float(20 + 2 * i)} for i in range(5)],
        )
        return compute_temperature_trends(df)

    def _falling_trend_df(self, spark):
        # -2°C/day << -SLOPE_THRESHOLD → clearly 'falling'
        df = _make_df(
            spark,
            [{"ts": _ts(i, 0), "temperature_c": float(20 - 2 * i)} for i in range(5)],
        )
        return compute_temperature_trends(df)

    def _stable_trend_df(self, spark):
        # temperatures change by 0.0001°C/day — below SLOPE_THRESHOLD
        tiny_slope_per_second = SLOPE_THRESHOLD / 100
        df = _make_df(
            spark,
            [
                {"ts": _ts(0, i), "temperature_c": 20.0 + i * tiny_slope_per_second * 3600}
                for i in range(5)
            ],
        )
        return compute_temperature_trends(df)

    def test_rising_direction(self, spark):
        pattern_df = build_trend_pattern_rows(self._rising_trend_df(spark), "job-test")
        data = json.loads(pattern_df.collect()[0].data)
        assert data["direction"] == "rising"

    def test_falling_direction(self, spark):
        pattern_df = build_trend_pattern_rows(self._falling_trend_df(spark), "job-test")
        data = json.loads(pattern_df.collect()[0].data)
        assert data["direction"] == "falling"

    def test_stable_direction(self, spark):
        pattern_df = build_trend_pattern_rows(self._stable_trend_df(spark), "job-test")
        data = json.loads(pattern_df.collect()[0].data)
        assert data["direction"] == "stable"

    def test_pattern_type(self, spark):
        pattern_df = build_trend_pattern_rows(self._rising_trend_df(spark), "job-test")
        assert pattern_df.collect()[0].pattern_type == "temperature_trend"


# ──────────────────────────────────────────────────────────────────────────────
# detect_temperature_anomalies
#
# Mathematical property used in test data design:
# With m identical "normal" values and 1 outlier (any different value),
# z(outlier) = sqrt(m) exactly (population stddev).
# So: m=4 → z=2 (below threshold), m=9 → z=3 (medium), m=25 → z=5 (high).
# ──────────────────────────────────────────────────────────────────────────────


class TestDetectTemperatureAnomalies:
    def _make_room_df(self, spark, room_id: str, temperatures: list[float]):
        rows = [
            {
                "event_id": f"evt-{room_id}-{i:03d}",
                "room_id": room_id,
                "ts": _ts(i % 5, i % 24),
                "temperature_c": t,
            }
            for i, t in enumerate(temperatures)
        ]
        return _make_df(spark, rows)

    def test_no_anomaly_below_min_count(self, spark):
        df = self._make_room_df(spark, "room-a", [20.0, 21.0, 22.0])  # 3 readings < 4
        result = detect_temperature_anomalies(df, "job-test")
        assert result.count() == 0

    def test_no_anomaly_z_below_threshold(self, spark):
        # m=4 normal values + 1 outlier → z(outlier) = sqrt(4) = 2.0 < Z_MEDIUM
        temps = [20.0] * 4 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        result = detect_temperature_anomalies(df, "job-test")
        assert result.count() == 0

    def test_medium_anomaly_z_equals_3(self, spark):
        # m=9 normal values + 1 outlier → z(outlier) = sqrt(9) = 3.0 >= Z_MEDIUM
        temps = [20.0] * 9 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        result = detect_temperature_anomalies(df, "job-test")
        assert result.count() == 1
        assert result.collect()[0].severity == "medium"

    def test_high_anomaly_z_equals_5(self, spark):
        # m=25 normal values + 1 outlier → z(outlier) = sqrt(25) = 5.0 >= Z_HIGH
        temps = [20.0] * 25 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        result = detect_temperature_anomalies(df, "job-test")
        assert result.count() == 1
        assert result.collect()[0].severity == "high"

    def test_anomaly_entity_id_is_room_id(self, spark):
        temps = [20.0] * 9 + [100.0]
        df = self._make_room_df(spark, "conf-b", temps)
        result = detect_temperature_anomalies(df, "job-test")
        assert result.collect()[0].entity_id == "conf-b"

    def test_anomaly_type_is_temperature(self, spark):
        temps = [20.0] * 9 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        result = detect_temperature_anomalies(df, "job-test")
        assert result.collect()[0].anomaly_type == "temperature"

    def test_isolated_to_anomalous_room(self, spark):
        # room-x has anomaly (z=3), room-y has no anomaly (z=2)

        anomalous_df = self._make_room_df(spark, "room-x", [20.0] * 9 + [100.0])
        normal_df = self._make_room_df(spark, "room-y", [20.0] * 4 + [100.0])
        combined = anomalous_df.union(normal_df)

        result = detect_temperature_anomalies(combined, "job-test")
        entity_ids = {row.entity_id for row in result.collect()}
        assert "room-x" in entity_ids
        assert "room-y" not in entity_ids

    def test_data_json_contains_z_score(self, spark):
        temps = [20.0] * 9 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        result = detect_temperature_anomalies(df, "job-test")
        data = json.loads(result.collect()[0].data)
        assert "z_score" in data
        assert abs(data["z_score"] - 3.0) < 0.01

    def test_room_stats_join_is_broadcast(self, spark, capsys):
        # Confirms the broadcast() hint actually takes effect, not just that
        # results are correct — a silently-dropped hint would still pass every
        # other test here but reintroduce the full shuffle this change removes.
        temps = [20.0] * 9 + [100.0]
        df = self._make_room_df(spark, "room-a", temps)
        detect_temperature_anomalies(df, "job-test").explain()
        assert "BroadcastHashJoin" in capsys.readouterr().out


class TestDetectOccupancyAnomalies:
    def _make_room_df(self, spark, occupancies: list[bool], hour_val: int = 3):
        rows = [
            {
                "event_id": f"evt-{i:03d}",
                "room_id": "room-a",
                "ts": _ts(0, hour_val),
                "occupancy": occ,
            }
            for i, occ in enumerate(occupancies)
        ]
        return _make_df(spark, rows)

    def test_detects_unusual_activity(self, spark):
        # 9 empty + 1 occupied at hour=3 → rate=0.1 < threshold → anomaly
        df = self._make_room_df(spark, [False] * 9 + [True])
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.count() == 1

    def test_no_anomaly_if_typically_occupied(self, spark):
        # 5 occupied at hour=10 → rate=1.0 → not unusual
        rows = [
            {"event_id": f"evt-{i:03d}", "room_id": "room-a", "ts": _ts(0, 10), "occupancy": True}
            for i in range(5)
        ]
        df = _make_df(spark, rows)
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.count() == 0

    def test_no_anomaly_if_not_occupied(self, spark):
        # All empty at hour=3 → no one there, no anomaly
        df = self._make_room_df(spark, [False] * 10)
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.count() == 0

    def test_anomaly_type_is_unusual_activity(self, spark):
        df = self._make_room_df(spark, [False] * 9 + [True])
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.collect()[0].anomaly_type == "unusual_activity"

    def test_severity_is_medium(self, spark):
        df = self._make_room_df(spark, [False] * 9 + [True])
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.collect()[0].severity == "medium"

    def test_threshold_boundary(self, spark):
        # rate = OCCUPANCY_ANOMALY_THRESHOLD exactly → NOT flagged (strictly less than)
        n = round(1 / OCCUPANCY_ANOMALY_THRESHOLD)
        df = self._make_room_df(spark, [False] * (n - 1) + [True])
        hourly_df = compute_hourly_occupancy(df)
        result = detect_occupancy_anomalies(df, hourly_df, "job-test")
        assert result.count() == 0

    def test_hourly_join_is_broadcast(self, spark, capsys):
        df = self._make_room_df(spark, [False] * 9 + [True])
        hourly_df = compute_hourly_occupancy(df)
        detect_occupancy_anomalies(df, hourly_df, "job-test").explain()
        assert "BroadcastHashJoin" in capsys.readouterr().out


class TestMain:
    ENV = {
        "S3_PROCESSED_PATH": "s3://bucket/processed",
        "DB_HOST": "localhost",
        "DB_NAME": "testdb",
        "DB_USER": "user",
        "DB_PASSWORD": "pass",
        "SPARK_MASTER": "local[*]",
    }

    def test_exits_if_env_var_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(SystemExit):
                main()

    @patch("jobs.analyze.write_anomalies")
    @patch("jobs.analyze.write_patterns")
    @patch("jobs.analyze.read_processed")
    @patch("jobs.analyze.build_spark")
    def test_skips_write_if_no_data(
        self, _spark, mock_read, mock_write_patterns, mock_write_anomalies
    ):
        mock_df = MagicMock()
        mock_df.count.return_value = 0
        mock_read.return_value = mock_df
        with patch.dict(os.environ, self.ENV):
            main()
        mock_write_patterns.assert_not_called()
        mock_write_anomalies.assert_not_called()

    @patch("jobs.analyze.write_anomalies")
    @patch("jobs.analyze.write_patterns")
    @patch("jobs.analyze.detect_occupancy_anomalies")
    @patch("jobs.analyze.detect_temperature_anomalies")
    @patch("jobs.analyze.build_trend_pattern_rows")
    @patch("jobs.analyze.compute_temperature_trends")
    @patch("jobs.analyze.build_occupancy_pattern_rows")
    @patch("jobs.analyze.compute_hourly_occupancy")
    @patch("jobs.analyze.read_processed")
    @patch("jobs.analyze.build_spark")
    def test_runs_full_pipeline(
        self,
        _spark,
        mock_read,
        _hourly,
        mock_occ_patterns,
        _trends,
        mock_trend_rows,
        mock_temp_anomalies,
        mock_occ_anomalies,
        mock_write_patterns,
        mock_write_anomalies,
    ):
        mock_df = MagicMock()
        mock_df.count.return_value = 10
        mock_read.return_value = mock_df
        mock_occ_df = MagicMock()
        mock_occ_df.count.return_value = 3
        mock_occ_patterns.return_value = mock_occ_df
        mock_trend_df = MagicMock()
        mock_trend_df.count.return_value = 2
        mock_trend_rows.return_value = mock_trend_df
        mock_temp_df = MagicMock()
        mock_temp_df.count.return_value = 1
        mock_temp_anomalies.return_value = mock_temp_df
        mock_occ_anom_df = MagicMock()
        mock_occ_anom_df.count.return_value = 1
        mock_occ_anomalies.return_value = mock_occ_anom_df
        with patch.dict(os.environ, self.ENV):
            main()
        assert mock_write_patterns.call_count == 2
        assert mock_write_anomalies.call_count == 2

    @patch("jobs.analyze.write_anomalies")
    @patch("jobs.analyze.write_patterns")
    @patch("jobs.analyze.detect_occupancy_anomalies")
    @patch("jobs.analyze.detect_temperature_anomalies")
    @patch("jobs.analyze.build_trend_pattern_rows")
    @patch("jobs.analyze.compute_temperature_trends")
    @patch("jobs.analyze.build_occupancy_pattern_rows")
    @patch("jobs.analyze.compute_hourly_occupancy")
    @patch("jobs.analyze.read_processed")
    @patch("jobs.analyze.build_spark")
    def test_skips_anomaly_write_if_none_detected(
        self,
        _spark,
        mock_read,
        _hourly,
        mock_occ_patterns,
        _trends,
        mock_trend_rows,
        mock_temp_anomalies,
        mock_occ_anomalies,
        mock_write_patterns,
        mock_write_anomalies,
    ):
        mock_df = MagicMock()
        mock_df.count.return_value = 10
        mock_read.return_value = mock_df
        mock_occ_df = MagicMock()
        mock_occ_df.count.return_value = 3
        mock_occ_patterns.return_value = mock_occ_df
        mock_trend_df = MagicMock()
        mock_trend_df.count.return_value = 2
        mock_trend_rows.return_value = mock_trend_df
        mock_temp_df = MagicMock()
        mock_temp_df.count.return_value = 0
        mock_temp_anomalies.return_value = mock_temp_df
        mock_occ_anom_df = MagicMock()
        mock_occ_anom_df.count.return_value = 0
        mock_occ_anomalies.return_value = mock_occ_anom_df
        with patch.dict(os.environ, self.ENV):
            main()
        mock_write_anomalies.assert_not_called()
