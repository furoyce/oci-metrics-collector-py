# OCI Metrics Collector

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9 or newer"></a>
  <a href="#installation"><img src="https://img.shields.io/badge/runtime-OCI%20Compute-2D7D9A?style=flat-square&logo=oracle&logoColor=white" alt="Runs on OCI Compute"></a>
  <a href="#vendor-neutral-otlp-export"><img src="https://img.shields.io/badge/integration-OTLP%2FHTTP-5E5CE6?style=flat-square&logo=opentelemetry&logoColor=white" alt="Vendor-neutral OTLP HTTP integration"></a>
  <a href="#license"><img src="https://img.shields.io/badge/license-MIT-2EA44F?style=flat-square" alt="MIT License"></a>
</p>

A Python collector for OCI compute instance metrics. It reads from **OCI Monitoring**, enriches the samples with Compute metadata, and ships the result to **Autonomous Database**, **OCI Log Analytics**, or any **OTLP-compatible telemetry pipeline**.

> [!IMPORTANT]
> **Third-party export is vendor-neutral.** Enable the `otlp` destination and route through an OpenTelemetry Collector to New Relic, Datadog, Splunk, or another supported backend. No vendor-specific writer or credential name exists in the Python implementation.

Designed for environments where **OCI Stack Monitoring is unavailable** and a customer needs to reuse OCI Monitoring service metrics in another observability platform.

## At A Glance

| Capability | Status |
|---|---|
| Read OCI `oci_computeagent` metrics with MQL | **Available** |
| Enrich samples with instance and shape metadata | **Available** |
| Write to Autonomous Database | **Available** |
| Write to OCI Log Analytics | **Available** |
| Emit OTLP/HTTP JSON gauge metrics | **Available** |
| Route through an OpenTelemetry Collector | **Recommended** |
| Expose a Prometheus scrape endpoint | **Not implemented** |

## Architecture

```mermaid
flowchart LR
    monitoring["OCI Monitoring\noci_computeagent"] --> collector["Collector\nMQL query + collection"]
    collector --> enricher["Enricher\ninstance metadata + derived fields"]
    enricher --> adb["Autonomous Database\ncurrent destination"]
    enricher --> loganalytics["OCI Log Analytics\ncurrent destination"]
    enricher --> otlp["OTLP/HTTP exporter\ncurrent generic destination"]
    otlp --> otel["OpenTelemetry Collector\nrecommended gateway"]
    otel --> newrelic["New Relic"]
    otel --> datadog["Datadog"]
    otel --> splunk["Splunk Observability"]
    otel --> other["Other backend"]
```

The Python collector owns OCI access, enrichment, metric naming, timestamps, and OTLP emission. The OpenTelemetry Collector owns vendor authentication, processing, buffering, and fan-out.

## Vendor-Neutral OTLP Export

### Recommendation

Run an OpenTelemetry Collector next to this process and configure `otlp.endpoint` as its HTTP metrics receiver. This repository remains responsible for querying OCI Monitoring and enriching the samples; the Collector handles one or more backend-specific exporters.

The integration is push-based. An additional OTEL Collector does not scrape OCI Monitoring and this repository does not expose Prometheus `/metrics`. A Prometheus endpoint remains a possible future compatibility bridge, but OTLP preserves the original OCI sample timestamps without introducing a second scrape schedule.

### Delivery Options

| Option | Label | Best fit | Additional work |
|---|---|---|---|
| Collector -> OTLP -> OpenTelemetry Collector -> backend(s) | **Recommended** | Portable routing, batching, retries, filtering, and fan-out | Run a Collector with its OTLP HTTP receiver and the required vendor exporters |
| Collector -> native vendor OTLP endpoint | **Conditional** | A single backend that accepts OTLP/HTTP JSON directly | Configure its HTTPS endpoint and authentication headers; verify that backend's encoding support |
| Collector -> Prometheus `/metrics` -> OTEL Collector -> backend | **Future bridge** | Teams that require Prometheus scraping | Add an HTTP endpoint, scrape security, timestamp policy, and cardinality controls |
| OCI Connector Hub -> Function, Object Storage, or Streaming -> backend | **OCI-native alternative** | An OCI-managed integration boundary | Build and operate the downstream OCI service or function; this does not reuse the enrichment pipeline |

### Export Contract

The export boundary should receive normalized metric samples after collection and enrichment:

```text
OTLP Gauge
  name:             oci.compute.cpu.utilization
  unit:             %
  value:            42.5
  timeUnixNano:     original OCI sample timestamp
  resource:
    service.name:   oci-metrics-collector
    cloud.provider: oci
    cloud.region:   us-ashburn-1
    cloud.account.id: <tenancy OCID>
    cloud.resource_id: <instance OCID>
    host.id:        <instance OCID>
    host.name:      <instance display name>
    oci.compartment.id: <compartment OCID>
    oci.compute.shape: VM.Standard.E5.Flex
  attributes:
    oci.metric.namespace: oci_computeagent
    oci.metric.statistic: mean
```

Use stable resource attributes for tenancy, region, compartment, and instance identity. Keep optional display attributes allowlisted, because instance-level dimensions can create high cardinality in third-party platforms.

### Implementation Status

- [x] Vendor-neutral OTLP/HTTP JSON gauge export.
- [x] Standard OTLP endpoint and header environment overrides.
- [x] Gzip compression plus point-count and payload-size batching.
- [x] OTLP partial-success handling and protocol-aware retry classification.
- [x] OCI resource attributes, source timestamps, metric units, and statistic labels.
- [x] Unit and pipeline tests for payloads, authentication headers, batching, security, and orchestration.
- [ ] Durable local queue and duplicate suppression across process restarts.
- [ ] Optional Prometheus exposition endpoint.

> [!CAUTION]
> OTLP delivery is at least once. A connection failure after a backend accepts a request can cause a retry and duplicate points. Use an OpenTelemetry Collector with a persistent queue when delivery durability matters, and monitor backend cardinality before enabling high-volume tenancy scopes.

### OTLP Configuration

The default endpoint is a local OpenTelemetry Collector receiver:

```yaml
otlp:
  enabled: true
  endpoint: "http://localhost:4318/v1/metrics"
  headers: {}
  timeout_seconds: 30
  batch_size: 1000
  max_payload_bytes: 4000000
  compression: "gzip"
  allow_insecure: false
```

For an OTLP-only deployment, also set `adb.enabled: false` and `log_analytics.enabled: false`.

Authentication headers use the standard comma-separated OTLP format. Percent-encode spaces, commas, and other reserved characters:

```bash
export OCI_METRICS_OTLP_HEADERS="Authorization=Bearer%20token"
```

The collector also recognizes `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, `OTEL_EXPORTER_OTLP_METRICS_HEADERS`, `OTEL_EXPORTER_OTLP_ENDPOINT`, and `OTEL_EXPORTER_OTLP_HEADERS`. A signal-agnostic `OTEL_EXPORTER_OTLP_ENDPOINT` automatically receives the `/v1/metrics` path.

### Backend Routing Examples

Use an OpenTelemetry Collector Contrib distribution when the pipeline needs the Datadog exporter:

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: "127.0.0.1:4318"

processors:
  batch: {}

exporters:
  otlphttp/new_relic:
    endpoint: "https://otlp.nr-data.net"
    headers:
      api-key: "${env:NEW_RELIC_LICENSE_KEY}"

  datadog/exporter:
    api:
      key: "${env:DD_API_KEY}"
      site: "${env:DD_SITE}"

  otlphttp/splunk:
    metrics_endpoint: "https://ingest.${env:SPLUNK_REALM}.observability.splunkcloud.com/v2/datapoint/otlp"
    headers:
      X-SF-Token: "${env:SPLUNK_ACCESS_TOKEN}"

service:
  pipelines:
    metrics:
      receivers: [otlp]
      processors: [batch]
      exporters: [otlphttp/new_relic, datadog/exporter, otlphttp/splunk]
```

Keep vendor tokens in the OpenTelemetry Collector environment or secret store. The Python collector needs no vendor-specific credentials when it sends to a local gateway.

## Metrics Collected

The collector issues one MQL query per `(metric, statistic)` pair listed in `config.metrics.metric_stats` and merges the results into a single wide row per `(instance, timestamp)`.

| Metric | Statistics | Description |
|---|---|---|
| `CpuUtilization` | mean, p99, p95, max | CPU activity as % of total time |
| `MemoryUtilization` | mean, p99, p95, max | Used memory as % of total |
| `LoadAverage` | p95 | OS-level load average |
| `MemoryAllocationStalls` | p95 | Memory allocation stalls per second |

Plus the following per-instance fields enriched from the Compute API:

| Field | Source | Description |
|---|---|---|
| `cpu_allocated_ocpus` | Compute API | OCPUs allocated to the instance |
| `memory_allocated_gbs` | Compute API | Memory (GB) allocated to the instance |
| `cpu_usage_ocpus` | Derived | `(CpuUtilization mean / 100) × cpu_allocated_ocpus` |
| `memory_used_gbs` | Derived | `(MemoryUtilization mean / 100) × memory_allocated_gbs` |

To add or change `(metric, statistic)` pairs, update **both** `config.yaml` (`metrics.metric_stats`) **and** `enricher.METRIC_STAT_FIELD_MAP` (which maps the pair to a record field / DB column).

## Prerequisites

### 1. OCI Configuration

- An OCI config file (`~/.oci/config`) with valid credentials, **OR**
- Instance Principal auth (for running on OCI compute)

### 2. IAM Policies

For a user / group:

```
Allow group <your-group> to read metrics in compartment <compartment-name>
Allow group <your-group> to read instances in compartment <compartment-name>
Allow group <your-group> to use log-analytics-log-group in compartment <compartment-name>
```

For tenancy-wide collection, grant the principal tenancy-level access and set
each `tenancies[].tenancy_id` to a tenancy OCID with
`compartment_strategy: tenancy_subtree`:

```
Allow group <your-group> to read metrics in tenancy
Allow group <your-group> to read instances in tenancy
Allow group <your-group> to inspect compartments in tenancy
Allow group <your-group> to use log-analytics-log-group in tenancy
```

For **instance principal** auth (running on an OCI compute instance), create a Dynamic Group that matches the instance, then grant it the same permissions:

```
# Dynamic Group matching rule (pick one)
instance.id = 'ocid1.instance.oc1..YOUR_INSTANCE_OCID'
# or: instance.compartment.id = 'ocid1.compartment.oc1..YOUR_COMPARTMENT_OCID'

# Policies
Allow dynamic-group <dg-name> to read metrics   in compartment <compartment-name>
Allow dynamic-group <dg-name> to read instances in compartment <compartment-name>
# Only if Log Analytics destination is enabled:
Allow dynamic-group <dg-name> to use log-analytics-log-group in compartment <compartment-name>
```

### 3. Autonomous Database (if enabled)

- An ADB instance with a wallet downloaded
- A database user with `CREATE TABLE` and `INSERT` privileges
- Wallet files unzipped to a local directory

### 4. Log Analytics (if enabled)

- Log Analytics service enabled in your tenancy
- A **Log Group** created
- A **custom Log Source** named `OCI Compute Metrics`:
  - Parser type: **JSON**
  - Entity type: **OCI Compute Instance** (optional but recommended)
- Optionally, **Log Analytics Entities** created for your compute instances

## Installation

```bash
# Clone the repository
git clone <repo-url>
cd oci-metrics-collector-py

# Install in development mode
pip install -e ".[dev]"
```

## Configuration

```bash
# Copy the example config
cp config.yaml.example config.yaml

# Edit with your values
vi config.yaml
```

### Environment Variables (for secrets)

```bash
export OCI_METRICS_ADB_PASSWORD="your_db_password"
export OCI_METRICS_ADB_WALLET_PASSWORD="your_wallet_password"
export OCI_METRICS_OTLP_HEADERS="Authorization=Bearer%20your_token"
```

### Source Tenancies

Configure one or more parent or child tenancies explicitly. Each tenancy is
collected in each listed region.

```yaml
tenancies:
  - name: "parent"
    tenancy_id: "ocid1.tenancy.oc1..xxxx"
    regions:
      - "us-ashburn-1"
      - "us-phoenix-1"
    compartment_strategy: "tenancy_subtree"

  - name: "child-a"
    tenancy_id: "ocid1.tenancy.oc1..yyyy"
    regions:
      - "us-ashburn-1"
    compartment_strategy: "tenancy_subtree"
```

With `tenancy_subtree`, Monitoring requests use the tenancy OCID as
`compartment_id` and set `compartment_id_in_subtree=True`. Enrichment
separately enumerates active accessible compartments and lists compute instances
in each compartment and region. Every record carries `source_tenancy_name`,
`source_tenancy_id`, and `region` metadata.

## Usage

### One-Shot Collection

```bash
# Collect metrics once and ship to all enabled destinations
oci-metrics-collector collect --config config.yaml
```

### Continuous Collection (Daemon Mode)

```bash
# Collect every 5 minutes
oci-metrics-collector collect --config config.yaml --continuous

# Override interval to 60 seconds
oci-metrics-collector collect --config config.yaml --continuous --interval 60
```

### Test Connectivity

```bash
# Verify all configured destination connectivity
oci-metrics-collector test-connection --config config.yaml
```

### Discover Available Metrics

```bash
# List all metrics in the oci_computeagent namespace
oci-metrics-collector discover --config config.yaml

# List all metrics across all namespaces
oci-metrics-collector discover --config config.yaml --namespace ""
```

## ADB Table Schema

The collector auto-creates this table on first run:

```sql
CREATE TABLE OCI_COMPUTE_METRICS (
    COLLECTION_TIME              TIMESTAMP,
    SOURCE_TENANCY_NAME          VARCHAR2(255),
    SOURCE_TENANCY_ID            VARCHAR2(255),
    REGION                       VARCHAR2(100),
    INSTANCE_ID                  VARCHAR2(255),
    INSTANCE_NAME                VARCHAR2(255),
    COMPARTMENT_ID               VARCHAR2(255),
    AVAILABILITY_DOMAIN          VARCHAR2(100),
    FAULT_DOMAIN                 VARCHAR2(100),
    SHAPE                        VARCHAR2(100),
    LIFECYCLE_STATE              VARCHAR2(50),
    CPU_ALLOCATED_OCPUS          NUMBER,
    MEMORY_ALLOCATED_GBS         NUMBER,
    CPU_UTILIZATION_PCT          NUMBER,   -- mean
    CPU_UTILIZATION_PCT_P99      NUMBER,
    CPU_UTILIZATION_PCT_P95      NUMBER,
    CPU_UTILIZATION_PCT_MAX      NUMBER,
    MEMORY_UTILIZATION_PCT       NUMBER,   -- mean
    MEMORY_UTILIZATION_PCT_P99   NUMBER,
    MEMORY_UTILIZATION_PCT_P95   NUMBER,
    MEMORY_UTILIZATION_PCT_MAX   NUMBER,
    LOAD_AVERAGE_P95             NUMBER,
    MEMORY_ALLOCATION_STALLS_P95 NUMBER,
    CPU_USAGE_OCPUS              NUMBER,
    MEMORY_USED_GBS              NUMBER,
    STATISTIC_TYPE               VARCHAR2(20),
    PRIMARY KEY (COLLECTION_TIME, INSTANCE_ID, STATISTIC_TYPE)
);
```

Notes on the schema:

- `COLLECTION_TIME` is plain `TIMESTAMP` (not `TIMESTAMP WITH TIME ZONE`) because Oracle ADB doesn't allow timezone-aware timestamps in a primary key (ORA-02329). Values are stored as UTC.
- `SOURCE_TENANCY_NAME`, `SOURCE_TENANCY_ID`, and `REGION` identify the configured source tenancy-region scope. `INSTANCE_ID` is treated as globally unique, so the primary key remains `(COLLECTION_TIME, INSTANCE_ID, STATISTIC_TYPE)`.
- One row per `(instance, timestamp)` holds **all** statistics — the percentile / max columns are populated alongside the mean. The plain `CPU_UTILIZATION_PCT` and `MEMORY_UTILIZATION_PCT` columns hold the **mean** (kept for backward compatibility with older collectors).
- New rows are written with `STATISTIC_TYPE = 'aggregate'`. Pre-existing rows from older versions of this collector keep their original `STATISTIC_TYPE` value (e.g. `'mean'`) and have `NULL` in the new percentile / max columns. The PK is unchanged.
- On startup, the writer queries `all_tab_columns` and runs `ALTER TABLE ADD` for any extended metric columns or source metadata columns that are missing — historical data is preserved with `NULL`s in the new columns.

### Writing to a different schema (e.g. `OCIRA_DEV`)

Set `adb.table_name` in `config.yaml` to a schema-qualified name:

```yaml
adb:
  table_name: "OCIRA_DEV.OCI_COMPUTE_METRICS"
```

The ADMIN user (or any user with `CREATE ANY TABLE` / `INSERT ANY TABLE`) can create and write the table in another schema.

### Example Queries for ML/Prediction

```sql
-- Average CPU utilization by instance over the last 7 days
SELECT instance_name, shape,
       ROUND(AVG(cpu_utilization_pct), 2) AS avg_cpu_pct,
       ROUND(AVG(memory_utilization_pct), 2) AS avg_mem_pct,
       ROUND(AVG(cpu_usage_ocpus), 2) AS avg_cpu_used,
       ROUND(AVG(memory_used_gbs), 2) AS avg_mem_used_gb
FROM oci_compute_metrics
WHERE collection_time >= SYSTIMESTAMP - INTERVAL '7' DAY
GROUP BY instance_name, shape
ORDER BY avg_cpu_pct DESC;

-- Identify underutilized instances (< 10% CPU, < 20% memory)
SELECT instance_name, shape,
       cpu_allocated_ocpus,
       ROUND(AVG(cpu_utilization_pct), 2) AS avg_cpu_pct,
       memory_allocated_gbs,
       ROUND(AVG(memory_utilization_pct), 2) AS avg_mem_pct
FROM oci_compute_metrics
WHERE collection_time >= SYSTIMESTAMP - INTERVAL '30' DAY
GROUP BY instance_name, shape, cpu_allocated_ocpus, memory_allocated_gbs
HAVING AVG(cpu_utilization_pct) < 10 AND AVG(memory_utilization_pct) < 20
ORDER BY cpu_allocated_ocpus DESC;
```

## Log Analytics Integration

Once data flows into Log Analytics, use **Log Explorer** queries like:

```
'Log Source' = 'OCI Compute Metrics'
| stats avg(cpu_utilization_pct) as avg_cpu,
        avg(memory_utilization_pct) as avg_mem
  by instance_name
| sort -avg_cpu
```

## Deploy on OCI Compute (Instance Principal + systemd)

This is the recommended setup for running the collector continuously against your own tenancy from an OCI compute instance. It uses instance principal auth (no API keys on disk) and systemd to keep the collector alive.

### 1. Create Dynamic Group + IAM policies

Match the compute instance in a Dynamic Group and grant it tenancy-level
`read metrics`, `read instances`, and `inspect compartments` permissions for
each configured source tenancy (see [IAM Policies](#2-iam-policies) above).

### 2. Install on the instance

```bash
git clone <repo-url> /home/opc/oci-metrics-collector-py
cd /home/opc/oci-metrics-collector-py
python3 -m venv venv
source venv/bin/activate
pip install -e .
```

### 3. Configure

```yaml
# config.yaml
oci:
  auth_method: "instance_principal"

tenancies:
  - name: "parent"
    tenancy_id: "ocid1.tenancy.oc1..xxxx"
    regions:
      - "us-ashburn-1"
    compartment_strategy: "tenancy_subtree"

adb:
  enabled: true
  wallet_dir: "/home/opc/wallet_<dbname>"
  dsn: "<dbname>_high"                            # or <dbname>_public_high for public endpoint
  user: "ADMIN"
  table_name: "OCI_COMPUTE_METRICS"               # or SCHEMA.TABLE
```

Use the tenancy OCID from the OCI Console or CLI. Instance metadata exposes the
instance compartment OCID, not the tenancy root OCID needed for
`tenancy_subtree`.

### 4. Store DB passwords for systemd

Create `/home/opc/.env` in **systemd EnvironmentFile format** — plain `KEY=VALUE`, **no `export`**, no surrounding quotes:

```ini
# /home/opc/.env
OCI_METRICS_ADB_PASSWORD=your_admin_password
OCI_METRICS_ADB_WALLET_PASSWORD=your_wallet_password
```

```bash
chmod 600 /home/opc/.env
```

> ⚠️ systemd's `EnvironmentFile=` does **not** interpret `export` and treats quotes literally. A file written with `export VAR="..."` will be silently ignored, causing `ORA-01017: invalid credential` at runtime.

### 5. Verify connectivity

```bash
set -a; source /home/opc/.env; set +a
source /home/opc/oci-metrics-collector-py/venv/bin/activate
oci-metrics-collector test-connection --config config.yaml
```

### 6. Install the systemd unit

Create `/etc/systemd/system/oci-metrics-collector.service`:

```ini
[Unit]
Description=OCI Metrics Collector
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=opc
WorkingDirectory=/home/opc/oci-metrics-collector-py
EnvironmentFile=/home/opc/.env
ExecStart=/home/opc/oci-metrics-collector-py/venv/bin/oci-metrics-collector collect --config config.yaml --continuous
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now oci-metrics-collector
sudo systemctl status oci-metrics-collector
sudo journalctl -u oci-metrics-collector -f
```

The service runs `--continuous` (5-minute cycles by default), so it's one long-lived process — don't also add a crontab entry.

### Why systemd, not cron / `/loop` / `/schedule`?

- The collector already has a built-in continuous mode with retries, connection pooling, and SIGTERM-based graceful shutdown. systemd gives it auto-restart on crash, auto-start on reboot, and `journalctl` logs for free.
- A crontab every 5 minutes would spawn a fresh process each cycle — new connection pool, new auth handshake, and risk of overlapping runs.
- Claude Code's `/loop` needs Claude to stay open in the terminal and is meant for dev-time polling.
- Claude Code's `/schedule` (triggers) spins up a full agent per run — overkill for calling one CLI.

## Troubleshooting

Issues encountered during real deployments and how to resolve them:

| Symptom | Cause | Fix |
|---|---|---|
| `ORA-01017: invalid credential` under systemd, but works interactively | `/home/opc/.env` uses shell `export VAR="..."`; systemd `EnvironmentFile=` ignores `export` and treats quotes literally | Rewrite as plain `KEY=VALUE`, no `export`, no quotes. `chmod 600`. Restart service. |
| `[Errno -2] Name or service not known` for the ADB hostname | Wallet uses a private endpoint hostname (e.g. `xxx.adb.<region>.oraclecloud.com`) that your VCN's DNS can't resolve | Either wire up a Private View DNS record for the ADB private endpoint in the VCN, or switch `adb.dsn` to the public alias (`<dbname>_public_high`) and allow the instance IP on the ADB ACL. |
| `ORA-12506: listener refused connection` on the public DSN | ADB Access Control List is blocking the compute instance's egress IP | Add the instance's public/NAT egress IP to the ADB network ACL, or use the private endpoint path. |
| `ORA-02329: Column of data type TIME/TIMESTAMP WITH TIME ZONE cannot be unique or a primary key` | Legacy DDL used `TIMESTAMP WITH TIME ZONE` in the PK | Already fixed in code — `COLLECTION_TIME` is plain `TIMESTAMP`. Drop any pre-existing table created with the old DDL. |
| `ORA-12838: cannot read/modify an object after modifying it in parallel` right after table creation | ADB defaults to parallel DML; MERGE immediately after DDL on the same object fails | Already fixed in code — the session issues `ALTER SESSION DISABLE PARALLEL DML` before the MERGE. |

## Development

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Run tests
pytest tests/ -v

# Run with coverage
pytest tests/ --cov=oci_metrics_collector --cov-report=term-missing
```

## References

- [OCI `summarize-metrics-data` command](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/monitoring/metric-data/summarize-metrics-data.html)
- [OpenTelemetry OTLP specification](https://opentelemetry.io/docs/specs/otlp/)
- [OpenTelemetry Collector OTLP receiver](https://github.com/open-telemetry/opentelemetry-collector/tree/main/receiver/otlpreceiver)
- [New Relic OTLP endpoint and metric guidance](https://docs.newrelic.com/docs/opentelemetry/best-practices/opentelemetry-otlp/)
- [Datadog OpenTelemetry integration](https://docs.datadoghq.com/integrations/otel/)
- [Splunk OTLP/HTTP exporter guidance](https://help.splunk.com/en/splunk-observability-cloud/manage-data/splunk-distribution-of-the-opentelemetry-collector/get-started-with-the-splunk-distribution-of-the-opentelemetry-collector/collector-components/exporters/otlphttp-exporter)
- [GitHub Mermaid diagrams in Markdown](https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/creating-diagrams)

## License

MIT
