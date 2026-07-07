"""
Unit tests for configuration loading and validation.
"""

import pytest

from oci_metrics_collector.config import iter_collection_scopes, load_config


def _write_config(path, tenancies_block):
    path.write_text(
        "\n".join(
            [
                "tenancies:",
                *tenancies_block,
            ]
        )
    )


def test_load_config_accepts_tenancy_sources(tmp_path):
    """The collector is configured by first-class tenancy sources."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            '    regions: ["us-ashburn-1", "us-phoenix-1"]',
            '    compartment_strategy: "tenancy_subtree"',
        ],
    )

    config = load_config(str(config_path))

    assert len(config.tenancies) == 1
    assert config.tenancies[0].name == "parent"
    assert config.tenancies[0].regions == ["us-ashburn-1", "us-phoenix-1"]


def test_iter_collection_scopes_expands_tenancy_regions(tmp_path):
    """Each tenancy region becomes an explicit collection scope."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            '    regions: "us-ashburn-1, us-phoenix-1"',
            '    compartment_strategy: "tenancy_subtree"',
        ],
    )

    scopes = list(iter_collection_scopes(load_config(str(config_path))))

    assert [s.region for s in scopes] == ["us-ashburn-1", "us-phoenix-1"]
    assert all(s.compartment_id == "ocid1.tenancy.oc1..parent" for s in scopes)
    assert all(s.compartment_id_in_subtree is True for s in scopes)


def test_load_config_rejects_missing_tenancies(tmp_path):
    """The old single-scope config model is no longer accepted."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "\n".join(
            [
                "scope:",
                '  compartment_id: "ocid1.tenancy.oc1..test"',
                "  compartment_id_in_subtree: true",
            ]
        )
    )

    with pytest.raises(ValueError, match="tenancies is required"):
        load_config(str(config_path))


def test_load_config_rejects_invalid_tenancy_ocid(tmp_path):
    """Tenancy sources must be rooted at tenancy OCIDs."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "child"',
            '    tenancy_id: "ocid1.compartment.oc1..not-tenancy"',
            '    regions: ["us-ashburn-1"]',
        ],
    )

    with pytest.raises(ValueError, match="tenancy OCID"):
        load_config(str(config_path))


def test_load_config_rejects_empty_regions(tmp_path):
    """A tenancy source must name at least one collection region."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            "    regions: []",
        ],
    )

    with pytest.raises(ValueError, match="regions"):
        load_config(str(config_path))


def test_load_config_rejects_unknown_compartment_strategy(tmp_path):
    """Only explicit supported compartment strategies are accepted."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            '    regions: ["us-ashburn-1"]',
            '    compartment_strategy: "single_compartment"',
        ],
    )

    with pytest.raises(ValueError, match="compartment_strategy"):
        load_config(str(config_path))


def test_load_config_reads_otlp_destination(tmp_path, monkeypatch):
    """OTLP settings load from YAML and secret headers can come from env."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            '    regions: ["us-ashburn-1"]',
            'otlp:',
            '  enabled: true',
            '  endpoint: "https://collector.example.com/v1/metrics"',
            '  batch_size: 25',
            '  max_payload_bytes: 500000',
            '  compression: "none"',
        ],
    )
    monkeypatch.setenv(
        "OCI_METRICS_OTLP_HEADERS",
        "Authorization=Bearer%20secret,X-SF-Token=access-token",
    )

    config = load_config(str(config_path))

    assert config.otlp.enabled is True
    assert config.otlp.endpoint.endswith("/v1/metrics")
    assert config.otlp.headers == {
        "Authorization": "Bearer secret",
        "X-SF-Token": "access-token",
    }
    assert config.otlp.batch_size == 25
    assert config.otlp.max_payload_bytes == 500000
    assert config.otlp.compression == "none"


def test_load_config_appends_metrics_path_to_standard_otlp_base_env(
    tmp_path,
    monkeypatch,
):
    """The signal-agnostic OTLP endpoint follows the standard path behavior."""
    config_path = tmp_path / "config.yaml"
    _write_config(
        config_path,
        [
            '  - name: "parent"',
            '    tenancy_id: "ocid1.tenancy.oc1..parent"',
            '    regions: ["us-ashburn-1"]',
        ],
    )
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "https://collector.example.com/otel",
    )

    config = load_config(str(config_path))

    assert config.otlp.endpoint == (
        "https://collector.example.com/otel/v1/metrics"
    )
