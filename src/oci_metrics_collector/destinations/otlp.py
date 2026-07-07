"""Vendor-neutral OTLP/HTTP metrics destination writer."""

import gzip
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple, Union
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .. import __version__
from ..config import CollectorConfig, OtlpConfig
from ..enricher import EnrichedMetricRecord

logger = logging.getLogger(__name__)

MAX_ATTRIBUTE_VALUE_LENGTH = 4096
HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
RESERVED_HEADERS = {
    "content-encoding",
    "content-length",
    "content-type",
    "host",
}
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
RETRYABLE_HTTP_STATUSES = {429, 502, 503, 504}

AttributeValue = Union[str, int, float, bool]


@dataclass(frozen=True)
class MetricDefinition:
    """Mapping from an enriched record field to an OTLP gauge metric."""

    field_name: str
    name: str
    description: str
    unit: str
    statistic: str


@dataclass(frozen=True)
class OtlpMetricPoint:
    """Normalized gauge point ready for OTLP/JSON serialization."""

    name: str
    description: str
    unit: str
    value: float
    time_unix_nano: int
    resource_attributes: Tuple[Tuple[str, AttributeValue], ...]
    attributes: Tuple[Tuple[str, AttributeValue], ...]


METRIC_DEFINITIONS: Tuple[MetricDefinition, ...] = (
    MetricDefinition(
        "cpu_utilization_pct",
        "oci.compute.cpu.utilization",
        "CPU utilization as a percentage of total time.",
        "%",
        "mean",
    ),
    MetricDefinition(
        "cpu_utilization_pct_p99",
        "oci.compute.cpu.utilization",
        "CPU utilization as a percentage of total time.",
        "%",
        "p99",
    ),
    MetricDefinition(
        "cpu_utilization_pct_p95",
        "oci.compute.cpu.utilization",
        "CPU utilization as a percentage of total time.",
        "%",
        "p95",
    ),
    MetricDefinition(
        "cpu_utilization_pct_max",
        "oci.compute.cpu.utilization",
        "CPU utilization as a percentage of total time.",
        "%",
        "max",
    ),
    MetricDefinition(
        "memory_utilization_pct",
        "oci.compute.memory.utilization",
        "Memory utilization as a percentage of total memory.",
        "%",
        "mean",
    ),
    MetricDefinition(
        "memory_utilization_pct_p99",
        "oci.compute.memory.utilization",
        "Memory utilization as a percentage of total memory.",
        "%",
        "p99",
    ),
    MetricDefinition(
        "memory_utilization_pct_p95",
        "oci.compute.memory.utilization",
        "Memory utilization as a percentage of total memory.",
        "%",
        "p95",
    ),
    MetricDefinition(
        "memory_utilization_pct_max",
        "oci.compute.memory.utilization",
        "Memory utilization as a percentage of total memory.",
        "%",
        "max",
    ),
    MetricDefinition(
        "load_average_p95",
        "oci.compute.load.average",
        "Operating system load average.",
        "1",
        "p95",
    ),
    MetricDefinition(
        "memory_allocation_stalls_p95",
        "oci.compute.memory.allocation_stalls",
        "Memory allocation stalls per second.",
        "{stall}/s",
        "p95",
    ),
    MetricDefinition(
        "cpu_allocated_ocpus",
        "oci.compute.cpu.allocated",
        "OCPUs allocated to the compute instance.",
        "1",
        "current",
    ),
    MetricDefinition(
        "memory_allocated_gbs",
        "oci.compute.memory.allocated",
        "Memory allocated to the compute instance.",
        "GiBy",
        "current",
    ),
    MetricDefinition(
        "cpu_usage_ocpus",
        "oci.compute.cpu.usage",
        "Derived OCPU usage from mean CPU utilization.",
        "1",
        "derived",
    ),
    MetricDefinition(
        "memory_used_gbs",
        "oci.compute.memory.used",
        "Derived memory usage from mean memory utilization.",
        "GiBy",
        "derived",
    ),
)


class OtlpExportError(RuntimeError):
    """Raised when an OTLP endpoint rejects or cannot receive metrics."""

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _timestamp_nanos(value: datetime) -> int:
    """Convert a metric timestamp to Unix epoch nanoseconds."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return int(value.timestamp()) * 1_000_000_000 + value.microsecond * 1000


def _normalize_attribute(value) -> Optional[AttributeValue]:
    """Normalize a resource or point attribute to an OTLP scalar."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None:
        return None
    return str(value)[:MAX_ATTRIBUTE_VALUE_LENGTH]


def _key_value(key: str, value: AttributeValue) -> dict:
    """Build one OTLP/JSON KeyValue with the correct AnyValue field."""
    if isinstance(value, bool):
        encoded_value = {"boolValue": value}
    elif isinstance(value, int):
        encoded_value = {"intValue": str(value)}
    elif isinstance(value, float):
        encoded_value = {"doubleValue": value}
    else:
        encoded_value = {"stringValue": value}
    return {"key": key, "value": encoded_value}


class OtlpWriter:
    """Export enriched OCI metrics as standards-compliant OTLP/HTTP JSON."""

    def __init__(self, config: CollectorConfig):
        self._config = config
        self._settings = config.otlp
        self._endpoint = self._validate_endpoint(self._settings)
        self._headers = self._validate_headers(self._settings.headers)
        self._validate_settings(self._settings)

    @staticmethod
    def _validate_endpoint(settings: OtlpConfig) -> str:
        """Validate transport security and endpoint structure."""
        if not isinstance(settings.endpoint, str):
            raise ValueError("otlp.endpoint must be an absolute HTTP(S) URL")

        endpoint = settings.endpoint.strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("otlp.endpoint must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError(
                "otlp.endpoint must not contain credentials, a query, or a fragment"
            )
        if (
            parsed.scheme == "http"
            and parsed.hostname not in LOOPBACK_HOSTS
            and not settings.allow_insecure
        ):
            raise ValueError(
                "Remote HTTP OTLP endpoints require otlp.allow_insecure=true"
            )
        return endpoint

    @staticmethod
    def _validate_headers(headers) -> Dict[str, str]:
        """Reject malformed headers and transport-header overrides."""
        if not isinstance(headers, dict):
            raise ValueError("otlp.headers must be a key/value mapping")

        validated: Dict[str, str] = {}
        for key, value in headers.items():
            if not isinstance(key, str) or not HEADER_NAME_PATTERN.fullmatch(key):
                raise ValueError(f"Invalid OTLP header name: {key!r}")
            if key.lower() in RESERVED_HEADERS:
                raise ValueError(f"OTLP header is managed by the exporter: {key}")
            normalized = str(value)
            if "\r" in normalized or "\n" in normalized:
                raise ValueError(f"Invalid OTLP header value for: {key}")
            validated[key] = normalized
        return validated

    @staticmethod
    def _validate_settings(settings: OtlpConfig) -> None:
        """Validate batching, timeout, compression, and security settings."""
        integer_fields = {
            "timeout_seconds": settings.timeout_seconds,
            "batch_size": settings.batch_size,
            "max_payload_bytes": settings.max_payload_bytes,
        }
        for name, value in integer_fields.items():
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"otlp.{name} must be a positive integer")
        if settings.compression not in {"gzip", "none"}:
            raise ValueError("otlp.compression must be 'gzip' or 'none'")
        if not isinstance(settings.allow_insecure, bool):
            raise ValueError("otlp.allow_insecure must be true or false")

    def _resource_attributes(
        self,
        record: EnrichedMetricRecord,
    ) -> Tuple[Tuple[str, AttributeValue], ...]:
        """Build stable resource identity attributes for one OCI instance."""
        values = {
            "service.name": "oci-metrics-collector",
            "service.version": __version__,
            "cloud.provider": "oci",
            "cloud.region": record.region,
            "cloud.account.id": record.source_tenancy_id,
            "cloud.availability_zone": record.availability_domain,
            "cloud.resource_id": record.instance_id,
            "host.id": record.instance_id,
            "host.name": record.instance_name,
            "oci.tenancy.name": record.source_tenancy_name,
            "oci.compartment.id": record.compartment_id,
            "oci.compute.shape": record.shape,
            "oci.lifecycle.state": record.lifecycle_state,
            "oci.fault.domain": record.fault_domain,
        }
        attributes = []
        for key, value in values.items():
            normalized = _normalize_attribute(value)
            if normalized is not None and normalized != "":
                attributes.append((key, normalized))
        return tuple(sorted(attributes))

    def _record_to_points(
        self,
        record: EnrichedMetricRecord,
    ) -> List[OtlpMetricPoint]:
        """Convert one enriched record into OTLP gauge points."""
        timestamp = _timestamp_nanos(record.collection_time)
        resource_attributes = self._resource_attributes(record)
        points: List[OtlpMetricPoint] = []

        for definition in METRIC_DEFINITIONS:
            value = getattr(record, definition.field_name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                logger.warning(
                    "Skipping non-numeric OTLP metric value: field=%s",
                    definition.field_name,
                )
                continue
            if not math.isfinite(float(value)):
                logger.warning(
                    "Skipping non-finite OTLP metric value: field=%s",
                    definition.field_name,
                )
                continue

            points.append(
                OtlpMetricPoint(
                    name=definition.name,
                    description=definition.description,
                    unit=definition.unit,
                    value=float(value),
                    time_unix_nano=timestamp,
                    resource_attributes=resource_attributes,
                    attributes=(
                        ("oci.metric.namespace", self._config.metrics.namespace),
                        ("oci.metric.statistic", definition.statistic),
                    ),
                )
            )

        return points

    @staticmethod
    def _build_request(points: List[OtlpMetricPoint]) -> dict:
        """Build a standards-compliant OTLP/JSON metrics export request."""
        resources: Dict[
            Tuple[Tuple[str, AttributeValue], ...],
            Dict[Tuple[str, str, str], List[OtlpMetricPoint]],
        ] = {}
        for point in points:
            metrics = resources.setdefault(point.resource_attributes, {})
            metric_key = (point.name, point.description, point.unit)
            metrics.setdefault(metric_key, []).append(point)

        resource_metrics_items = []
        for resource_attributes, metrics in resources.items():
            metric_items = []

            for (name, description, unit), metric_points in metrics.items():
                data_points = []
                for point in metric_points:
                    data_points.append(
                        {
                            "attributes": [
                                _key_value(key, value)
                                for key, value in point.attributes
                            ],
                            "timeUnixNano": str(point.time_unix_nano),
                            "asDouble": point.value,
                        }
                    )
                metric_items.append(
                    {
                        "name": name,
                        "description": description,
                        "unit": unit,
                        "gauge": {"dataPoints": data_points},
                    }
                )

            resource_metrics_items.append(
                {
                    "resource": {
                        "attributes": [
                            _key_value(key, value)
                            for key, value in resource_attributes
                        ]
                    },
                    "scopeMetrics": [
                        {
                            "scope": {
                                "name": "oci-metrics-collector",
                                "version": __version__,
                            },
                            "metrics": metric_items,
                        }
                    ],
                }
            )

        return {"resourceMetrics": resource_metrics_items}

    @classmethod
    def _serialize_request(cls, points: List[OtlpMetricPoint]) -> bytes:
        """Serialize an OTLP/JSON request to compact UTF-8 bytes."""
        return json.dumps(
            cls._build_request(points),
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")

    def _split_for_size(
        self,
        points: List[OtlpMetricPoint],
    ) -> Iterable[Tuple[bytes, int]]:
        """Recursively split a batch until its JSON fits the size limit."""
        payload = self._serialize_request(points)
        if len(payload) <= self._settings.max_payload_bytes:
            yield payload, len(points)
            return
        if len(points) == 1:
            raise ValueError("A single OTLP metric exceeds otlp.max_payload_bytes")

        midpoint = len(points) // 2
        yield from self._split_for_size(points[:midpoint])
        yield from self._split_for_size(points[midpoint:])

    def _iter_payloads(
        self,
        points: List[OtlpMetricPoint],
    ) -> Iterable[Tuple[bytes, int]]:
        """Yield OTLP/JSON payloads bounded by point count and byte size."""
        for start in range(0, len(points), self._settings.batch_size):
            batch = points[start : start + self._settings.batch_size]
            yield from self._split_for_size(batch)

    def _post(self, payload: bytes) -> None:
        """POST one OTLP/JSON request and validate partial success."""
        if self._settings.compression == "gzip":
            body = gzip.compress(payload, mtime=0)
        else:
            body = payload

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "User-Agent": f"oci-metrics-collector/{__version__}",
        }
        if self._settings.compression == "gzip":
            headers["Content-Encoding"] = "gzip"
        headers.update(self._headers)

        request = Request(
            self._endpoint,
            data=body,
            headers=headers,
            method="POST",
        )

        try:
            with urlopen(request, timeout=self._settings.timeout_seconds) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                response_body = response.read()
        except HTTPError as exc:
            response_body = exc.read().decode("utf-8", errors="replace")[:500]
            raise OtlpExportError(
                f"OTLP request failed: status={exc.code}, body={response_body}",
                status=exc.code,
                retryable=exc.code in RETRYABLE_HTTP_STATUSES,
            ) from exc
        except URLError as exc:
            raise OtlpExportError(
                f"OTLP request failed: {exc.reason}",
                retryable=True,
            ) from exc
        except OSError as exc:
            raise OtlpExportError(
                f"OTLP request failed: {exc}",
                retryable=True,
            ) from exc

        if status != 200:
            raise OtlpExportError(
                f"OTLP endpoint returned unexpected status={status}",
                status=status,
            )

        if response_body:
            try:
                response_message = json.loads(response_body)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise OtlpExportError(
                    "OTLP endpoint returned an invalid JSON response",
                    status=status,
                ) from exc
            if not isinstance(response_message, dict):
                raise OtlpExportError(
                    "OTLP endpoint returned a non-object JSON response",
                    status=status,
                )
            partial = response_message.get("partialSuccess", {})
            if not isinstance(partial, dict):
                raise OtlpExportError(
                    "OTLP endpoint returned invalid partialSuccess data",
                    status=status,
                )
            try:
                rejected = int(partial.get("rejectedDataPoints", 0))
            except (TypeError, ValueError) as exc:
                raise OtlpExportError(
                    "OTLP endpoint returned an invalid rejectedDataPoints value",
                    status=status,
                ) from exc
            if rejected:
                raise OtlpExportError(
                    "OTLP endpoint partially rejected "
                    f"{rejected} data point(s): "
                    f"{partial.get('errorMessage', '')}",
                    status=status,
                )
            if partial.get("errorMessage"):
                logger.warning(
                    "OTLP endpoint accepted the batch with a warning: %s",
                    partial["errorMessage"],
                )

    def write(self, records: List[EnrichedMetricRecord]) -> int:
        """Export records and return the number that produced accepted points."""
        if not records:
            logger.info("No records to export through OTLP")
            return 0

        points: List[OtlpMetricPoint] = []
        exported_records = 0
        for record in records:
            record_points = self._record_to_points(record)
            if record_points:
                exported_records += 1
                points.extend(record_points)

        if not points:
            logger.info("No numeric metric values to export through OTLP")
            return 0

        payload_count = 0
        for payload, point_count in self._iter_payloads(points):
            self._post(payload)
            payload_count += 1
            logger.info("OTLP batch accepted: metric_points=%d", point_count)

        logger.info(
            "Exported %d source records as %d OTLP points in %d batch(es)",
            exported_records,
            len(points),
            payload_count,
        )
        return exported_records

    def test_connection(self) -> bool:
        """Verify endpoint reachability without sending synthetic telemetry."""
        headers = {
            "Accept": "application/json",
            "User-Agent": f"oci-metrics-collector/{__version__}",
        }
        headers.update(self._headers)
        request = Request(self._endpoint, headers=headers, method="HEAD")
        try:
            with urlopen(request, timeout=self._settings.timeout_seconds) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                if status in (200, 204, 405):
                    logger.info("OTLP endpoint reachability test: OK")
                    return True
                logger.error("OTLP endpoint test FAILED: status=%d", status)
                return False
        except HTTPError as exc:
            if exc.code == 405:
                logger.info("OTLP endpoint reachability test: OK")
                return True
            logger.error("OTLP endpoint test FAILED: status=%d", exc.code)
            return False
        except (URLError, OSError) as exc:
            logger.error("OTLP endpoint test FAILED: %s", exc)
            return False

    def close(self) -> None:
        """Release destination resources; urllib has no persistent pool here."""
        return None
