"""Unit tests for destination wiring in the collection orchestrator."""

from unittest.mock import MagicMock, patch

from oci_metrics_collector.config import (
    AdbConfig,
    CollectorConfig,
    LogAnalyticsConfig,
    OtlpConfig,
)
from oci_metrics_collector.destinations.otlp import OtlpExportError
from oci_metrics_collector.orchestrator import MetricsOrchestrator


@patch("oci_metrics_collector.orchestrator.enrich_metrics")
@patch("oci_metrics_collector.orchestrator.collect_metrics")
@patch("oci_metrics_collector.orchestrator.OtlpWriter")
def test_otlp_is_wired_into_collection_summary(
    mock_writer_class,
    mock_collect,
    mock_enrich,
):
    """Enabled OTLP receives enriched records and reports its count."""
    config = CollectorConfig(
        adb=AdbConfig(enabled=False),
        log_analytics=LogAnalyticsConfig(enabled=False),
        otlp=OtlpConfig(enabled=True),
    )
    datapoints = [MagicMock()]
    enriched = [MagicMock()]
    mock_collect.return_value = datapoints
    mock_enrich.return_value = enriched
    writer = mock_writer_class.return_value
    writer.write.return_value = 1

    orchestrator = MetricsOrchestrator(config)
    summary = orchestrator.run_once()

    writer.write.assert_called_once_with(enriched)
    assert summary["otlp_records_written"] == 1
    assert summary["errors"] == []


@patch("oci_metrics_collector.orchestrator.enrich_metrics")
@patch("oci_metrics_collector.orchestrator.collect_metrics")
@patch("oci_metrics_collector.orchestrator.OtlpWriter")
def test_non_retryable_otlp_rejection_is_not_retried(
    mock_writer_class,
    mock_collect,
    mock_enrich,
):
    """Permanent OTLP rejections fail once instead of duplicating data."""
    config = CollectorConfig(
        adb=AdbConfig(enabled=False),
        log_analytics=LogAnalyticsConfig(enabled=False),
        otlp=OtlpConfig(enabled=True),
    )
    mock_collect.return_value = [MagicMock()]
    mock_enrich.return_value = [MagicMock()]
    writer = mock_writer_class.return_value
    writer.write.side_effect = OtlpExportError(
        "invalid payload",
        status=400,
        retryable=False,
    )

    summary = MetricsOrchestrator(config).run_once()

    writer.write.assert_called_once()
    assert summary["otlp_records_written"] == 0
    assert summary["errors"] == ["OTLP export failed: invalid payload"]


@patch("oci_metrics_collector.orchestrator.time.sleep")
@patch("oci_metrics_collector.orchestrator.enrich_metrics")
@patch("oci_metrics_collector.orchestrator.collect_metrics")
@patch("oci_metrics_collector.orchestrator.OtlpWriter")
def test_retryable_otlp_failure_uses_orchestrator_backoff(
    mock_writer_class,
    mock_collect,
    mock_enrich,
    mock_sleep,
):
    """Transient OTLP failures use the existing bounded retry policy."""
    config = CollectorConfig(
        adb=AdbConfig(enabled=False),
        log_analytics=LogAnalyticsConfig(enabled=False),
        otlp=OtlpConfig(enabled=True),
    )
    mock_collect.return_value = [MagicMock()]
    enriched = [MagicMock()]
    mock_enrich.return_value = enriched
    writer = mock_writer_class.return_value
    writer.write.side_effect = [
        OtlpExportError("unavailable", status=503, retryable=True),
        1,
    ]

    summary = MetricsOrchestrator(config).run_once()

    assert writer.write.call_count == 2
    mock_sleep.assert_called_once_with(2)
    assert summary["otlp_records_written"] == 1
    assert summary["errors"] == []
