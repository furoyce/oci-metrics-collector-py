"""
Unit tests for destination writers (ADB, Log Analytics, and OTLP).
"""

import gzip
import json
from io import BytesIO
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import pytest

from oci_metrics_collector.config import (
    AdbConfig,
    CollectorConfig,
    LogAnalyticsConfig,
    OciAuthConfig,
    OtlpConfig,
    TenancyConfig,
)
from oci_metrics_collector.destinations.adb import AdbWriter
from oci_metrics_collector.destinations.log_analytics import LogAnalyticsWriter
from oci_metrics_collector.destinations.otlp import (
    OtlpExportError,
    OtlpWriter,
)
from oci_metrics_collector.enricher import EnrichedMetricRecord


def _make_record(
    instance_id="ocid1.instance.oc1..inst1",
    instance_name="web-server-01",
    cpu_pct=45.2,
    mem_pct=72.8,
    cpu_usage=1.808,
    mem_used=46.592,
):
    """Create a sample EnrichedMetricRecord."""
    return EnrichedMetricRecord(
        collection_time=datetime(2026, 4, 13, 10, 0, 0, tzinfo=timezone.utc),
        source_tenancy_name="parent",
        source_tenancy_id="ocid1.tenancy.oc1..test",
        region="us-ashburn-1",
        instance_id=instance_id,
        instance_name=instance_name,
        compartment_id="ocid1.compartment.oc1..test",
        availability_domain="US-ASHBURN-AD-1",
        fault_domain="FAULT-DOMAIN-1",
        shape="VM.Standard.E4.Flex",
        lifecycle_state="RUNNING",
        cpu_allocated_ocpus=4.0,
        memory_allocated_gbs=64.0,
        cpu_utilization_pct=cpu_pct,
        memory_utilization_pct=mem_pct,
        cpu_usage_ocpus=cpu_usage,
        memory_used_gbs=mem_used,
        statistic_type="mean",
    )


class TestLogAnalyticsPayloadFormat:
    """Test the JSON payload structure for Log Analytics upload."""

    @pytest.fixture
    def config(self):
        return CollectorConfig(
            oci=OciAuthConfig(auth_method="config_file"),
            tenancies=[
                TenancyConfig(
                    name="parent",
                    tenancy_id="ocid1.tenancy.oc1..test",
                    regions=["us-ashburn-1"],
                )
            ],
            log_analytics=LogAnalyticsConfig(
                enabled=True,
                namespace="test_ns",
                log_group_id="ocid1.loganalyticsloggroup.oc1..test",
                log_source_name="OCI Compute Metrics",
                entity_mapping={
                    "ocid1.instance.oc1..inst1": "ocid1.loganalyticsentity.oc1..entity1",
                },
            ),
        )

    @patch("oci_metrics_collector.destinations.log_analytics._build_oci_config")
    def test_payload_structure(self, mock_build_config, config):
        """Verify the JSON payload has the correct top-level structure."""
        mock_build_config.return_value = ({}, None)

        with patch("oci.log_analytics.LogAnalyticsClient"):
            writer = LogAnalyticsWriter(config)

        records = [_make_record()]
        payload = writer._build_payload(records)

        assert "metadata" in payload
        assert "logEvents" in payload
        assert payload["metadata"]["collector"] == "oci-metrics-collector-py"
        assert len(payload["logEvents"]) == 1

    @patch("oci_metrics_collector.destinations.log_analytics._build_oci_config")
    def test_log_event_structure(self, mock_build_config, config):
        """Verify individual logEvent entries."""
        mock_build_config.return_value = ({}, None)

        with patch("oci.log_analytics.LogAnalyticsClient"):
            writer = LogAnalyticsWriter(config)

        records = [_make_record()]
        payload = writer._build_payload(records)

        event = payload["logEvents"][0]
        assert event["logSourceName"] == "OCI Compute Metrics"
        assert event["entityId"] == "ocid1.loganalyticsentity.oc1..entity1"
        assert len(event["logRecords"]) == 1

        # Verify log record is valid JSON
        log_line = json.loads(event["logRecords"][0])
        assert log_line["instance_name"] == "web-server-01"
        assert log_line["source_tenancy_name"] == "parent"
        assert log_line["source_tenancy_id"] == "ocid1.tenancy.oc1..test"
        assert log_line["region"] == "us-ashburn-1"
        assert log_line["cpu_utilization_pct"] == 45.2
        assert log_line["memory_utilization_pct"] == 72.8

    @patch("oci_metrics_collector.destinations.log_analytics._build_oci_config")
    def test_grouping_by_instance(self, mock_build_config, config):
        """Verify records are grouped by instance_id."""
        mock_build_config.return_value = ({}, None)

        with patch("oci.log_analytics.LogAnalyticsClient"):
            writer = LogAnalyticsWriter(config)

        records = [
            _make_record(instance_id="ocid1.instance.oc1..inst1"),
            _make_record(instance_id="ocid1.instance.oc1..inst2",
                         instance_name="db-server-01"),
            _make_record(instance_id="ocid1.instance.oc1..inst1"),
        ]
        payload = writer._build_payload(records)

        # Should have 2 logEvents (grouped by instance)
        assert len(payload["logEvents"]) == 2

        # inst1 should have 2 log records
        inst1_event = next(
            e for e in payload["logEvents"]
            if any("inst1" in lr for lr in e["logRecords"])
        )
        assert len(inst1_event["logRecords"]) == 2

    @patch("oci_metrics_collector.destinations.log_analytics._build_oci_config")
    def test_no_entity_mapping(self, mock_build_config, config):
        """Verify events without entity mapping omit entityId."""
        config.log_analytics.entity_mapping = {}
        mock_build_config.return_value = ({}, None)

        with patch("oci.log_analytics.LogAnalyticsClient"):
            writer = LogAnalyticsWriter(config)

        records = [_make_record()]
        payload = writer._build_payload(records)

        event = payload["logEvents"][0]
        assert "entityId" not in event


class TestAdbRecordConversion:
    """Test the ADB record-to-row conversion."""

    def test_migrate_columns_adds_source_metadata_without_key_change(self):
        """Conservative migration adds columns only, not PK/unique constraints."""
        writer = AdbWriter(CollectorConfig(adb=AdbConfig(enabled=True)))
        cursor = MagicMock()
        cursor.fetchall.return_value = [
            ("COLLECTION_TIME",),
            ("INSTANCE_ID",),
            ("STATISTIC_TYPE",),
        ]

        writer._migrate_columns(
            cursor,
            owner="ADMIN",
            short_name="OCI_COMPUTE_METRICS",
            full_name="OCI_COMPUTE_METRICS",
        )

        ddl = cursor.execute.call_args_list[-1].args[0]
        assert "ALTER TABLE OCI_COMPUTE_METRICS ADD" in ddl
        assert "SOURCE_TENANCY_NAME VARCHAR2(255)" in ddl
        assert "SOURCE_TENANCY_ID VARCHAR2(255)" in ddl
        assert "REGION VARCHAR2(100)" in ddl
        assert "PRIMARY KEY" not in ddl
        assert "UNIQUE" not in ddl

    def test_adb_row_includes_source_metadata(self):
        """Verify source tenancy and region are bound for ADB writes."""
        writer = AdbWriter(
            CollectorConfig(
                adb=AdbConfig(enabled=True),
                tenancies=[
                    TenancyConfig(
                        name="parent",
                        tenancy_id="ocid1.tenancy.oc1..test",
                        regions=["us-ashburn-1"],
                    )
                ],
            )
        )

        row = writer._record_to_row(_make_record())

        assert row["source_tenancy_name"] == "parent"
        assert row["source_tenancy_id"] == "ocid1.tenancy.oc1..test"
        assert row["region"] == "us-ashburn-1"

    def test_record_fields(self):
        """Verify all expected fields are present in the record."""
        record = _make_record()
        assert record.collection_time is not None
        assert record.instance_id == "ocid1.instance.oc1..inst1"
        assert record.source_tenancy_name == "parent"
        assert record.source_tenancy_id == "ocid1.tenancy.oc1..test"
        assert record.region == "us-ashburn-1"
        assert record.cpu_allocated_ocpus == 4.0
        assert record.memory_allocated_gbs == 64.0
        assert record.cpu_utilization_pct == 45.2
        assert record.memory_utilization_pct == 72.8
        assert record.cpu_usage_ocpus == 1.808
        assert record.memory_used_gbs == 46.592
        assert record.statistic_type == "mean"

    def test_record_with_none_values(self):
        """Verify record handles None derived values."""
        record = EnrichedMetricRecord(
            collection_time=datetime(2026, 4, 13, tzinfo=timezone.utc),
            source_tenancy_name="parent",
            source_tenancy_id="ocid1.tenancy.oc1..test",
            region="us-ashburn-1",
            instance_id="ocid1.instance.oc1..inst1",
            instance_name="test",
            compartment_id="ocid1.compartment.oc1..test",
            availability_domain="AD-1",
            fault_domain=None,
            shape="UNKNOWN",
            lifecycle_state="RUNNING",
            cpu_allocated_ocpus=None,
            memory_allocated_gbs=None,
            cpu_utilization_pct=50.0,
            memory_utilization_pct=None,
            cpu_usage_ocpus=None,
            memory_used_gbs=None,
        )
        # Should not raise
        assert record.cpu_allocated_ocpus is None
        assert record.memory_used_gbs is None


class TestOtlpPayload:
    """Test OTLP/JSON construction and HTTP transport."""

    @pytest.fixture
    def config(self):
        return CollectorConfig(
            otlp=OtlpConfig(
                enabled=True,
                endpoint="https://collector.example.com/v1/metrics",
                headers={"Authorization": "Bearer secret"},
                batch_size=100,
                max_payload_bytes=4_000_000,
                compression="none",
            )
        )

    def test_record_to_metric_points(self, config):
        """Record fields become OTLP gauges with OCI resource attributes."""
        writer = OtlpWriter(config)

        points = writer._record_to_points(_make_record())

        assert len(points) == 6
        assert points[0].time_unix_nano == 1776074400000000000
        resource_attributes = dict(points[0].resource_attributes)
        assert resource_attributes["cloud.provider"] == "oci"
        assert resource_attributes["host.id"] == "ocid1.instance.oc1..inst1"
        metric_names = {point.name for point in points}
        assert "oci.compute.cpu.utilization" in metric_names
        assert "oci.compute.memory.utilization" in metric_names
        cpu_point = next(
            point
            for point in points
            if point.name == "oci.compute.cpu.utilization"
        )
        assert cpu_point.unit == "%"
        assert cpu_point.value == 45.2
        assert dict(cpu_point.attributes)["oci.metric.statistic"] == "mean"

    def test_build_request_is_otlp_json(self, config):
        """The request follows the OTLP protobuf JSON field mapping."""
        writer = OtlpWriter(config)
        points = writer._record_to_points(_make_record())

        request = writer._build_request(points)

        assert len(request["resourceMetrics"]) == 1
        scope_metrics = request["resourceMetrics"][0]["scopeMetrics"][0]
        assert scope_metrics["scope"]["name"] == "oci-metrics-collector"
        metric_names = {metric["name"] for metric in scope_metrics["metrics"]}
        assert "oci.compute.cpu.utilization" in metric_names
        cpu_metric = next(
            metric
            for metric in scope_metrics["metrics"]
            if metric["name"] == "oci.compute.cpu.utilization"
        )
        data_point = cpu_metric["gauge"]["dataPoints"][0]
        assert data_point["asDouble"] == 45.2
        assert data_point["timeUnixNano"] == "1776074400000000000"

    def test_write_batches_by_metric_count(self, config):
        """Large writes are split into configured OTLP point batches."""
        # _make_record() contains six non-null metric values.
        config.otlp.batch_size = 6
        writer = OtlpWriter(config)

        with patch.object(writer, "_post") as mock_post:
            count = writer.write([_make_record(), _make_record(instance_id="inst2")])

        assert count == 2
        assert mock_post.call_count == 2
        for call in mock_post.call_args_list:
            parsed = json.loads(call.args[0])
            assert len(parsed["resourceMetrics"]) == 1

    @patch("oci_metrics_collector.destinations.otlp.urlopen")
    def test_post_uses_otlp_headers_and_accepts_success(
        self,
        mock_urlopen,
        config,
    ):
        """Successful POSTs use OTLP JSON and configured auth headers."""
        response = MagicMock()
        response.status = 200
        response.read.return_value = b""
        response.__enter__.return_value = response
        mock_urlopen.return_value = response

        writer = OtlpWriter(config)
        assert writer.write([_make_record()]) == 1

        request = mock_urlopen.call_args.args[0]
        assert request.full_url == "https://collector.example.com/v1/metrics"
        assert request.get_method() == "POST"
        assert request.headers["Authorization"] == "Bearer secret"
        assert request.headers["Content-type"] == "application/json"
        parsed = json.loads(request.data)
        assert parsed["resourceMetrics"]

    @patch("oci_metrics_collector.destinations.otlp.urlopen")
    def test_gzip_compression_sets_transport_header(
        self,
        mock_urlopen,
        config,
    ):
        """Gzip transport remains valid OTLP JSON after decompression."""
        config.otlp.compression = "gzip"
        response = MagicMock()
        response.status = 200
        response.read.return_value = b""
        response.__enter__.return_value = response
        mock_urlopen.return_value = response

        writer = OtlpWriter(config)
        writer.write([_make_record()])

        request = mock_urlopen.call_args.args[0]
        assert request.headers["Content-encoding"] == "gzip"
        parsed = json.loads(gzip.decompress(request.data))
        assert parsed["resourceMetrics"]

    @patch("oci_metrics_collector.destinations.otlp.urlopen")
    def test_http_error_surfaces_to_orchestrator_retry(
        self,
        mock_urlopen,
        config,
    ):
        """Endpoint failures surface to the orchestrator retry policy."""
        error = HTTPError(
            "https://collector.example.com/v1/metrics",
            429,
            "rate limited",
            {},
            BytesIO(b"rate limited"),
        )
        mock_urlopen.side_effect = error

        writer = OtlpWriter(config)

        with pytest.raises(OtlpExportError, match="status=429") as exc_info:
            writer.write([_make_record()])
        assert exc_info.value.retryable is True

    @patch("oci_metrics_collector.destinations.otlp.urlopen")
    def test_partial_success_is_reported_as_failure(
        self,
        mock_urlopen,
        config,
    ):
        """Rejected OTLP points are not counted as a successful export."""
        response = MagicMock()
        response.status = 200
        response.read.return_value = json.dumps(
            {
                "partialSuccess": {
                    "rejectedDataPoints": "2",
                    "errorMessage": "invalid attributes",
                }
            }
        ).encode("utf-8")
        response.__enter__.return_value = response
        mock_urlopen.return_value = response

        writer = OtlpWriter(config)

        with pytest.raises(OtlpExportError, match="partially rejected 2") as exc_info:
            writer.write([_make_record()])
        assert exc_info.value.retryable is False

    def test_endpoint_and_header_security_validation(self):
        """Secrets require safe headers and explicit insecure HTTP opt-in."""
        with pytest.raises(ValueError, match="allow_insecure"):
            OtlpWriter(
                CollectorConfig(
                    otlp=OtlpConfig(
                        enabled=True,
                        endpoint="http://collector.example.com/v1/metrics",
                    )
                )
            )

        with pytest.raises(ValueError, match="Invalid OTLP header value"):
            OtlpWriter(
                CollectorConfig(
                    otlp=OtlpConfig(
                        enabled=True,
                        headers={"Authorization": "secret\r\nInjected: true"},
                    ),
                )
            )

        with pytest.raises(ValueError, match="managed by the exporter"):
            OtlpWriter(
                CollectorConfig(
                    otlp=OtlpConfig(
                        enabled=True,
                        headers={"Content-Type": "application/json"},
                    ),
                )
            )
