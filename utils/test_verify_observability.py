#!/usr/bin/env python3
"""Tests for the unified observability verification module."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_test_helpers import REPO_ROOT
from verify_observability import _parse_am_matcher, verify_observability


def _write_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _valid_dashboard_cm(
    name: str = "sample-dashboard",
    *,
    substitute_disabled: bool = True,
    panels: list[dict[str, Any]] | None = None,
    dashboard: dict[str, Any] | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    payload = (
        dashboard
        if dashboard is not None
        else {
            "title": "Sample Dashboard",
            "panels": panels
            if panels is not None
            else [
                {
                    "id": 1,
                    "type": "stat",
                    "title": "A",
                    "gridPos": {"x": 0, "y": 0, "w": 12, "h": 4},
                },
                {
                    "id": 2,
                    "type": "stat",
                    "title": "B",
                    "gridPos": {"x": 12, "y": 0, "w": 12, "h": 4},
                },
            ],
        }
    )
    metadata: dict[str, Any] = {
        "name": name,
        "namespace": "monitoring",
        "labels": {"grafana_dashboard": "1"},
    }
    if substitute_disabled:
        metadata["annotations"] = {"kustomize.toolkit.fluxcd.io/substitute": "disabled"}
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": metadata,
        "data": {filename or f"{name}.json": json.dumps(payload)},
    }


def _valid_prometheus_rule(
    name: str = "sample-alerts",
    *,
    severity: str = "warning",
    include_for: bool = True,
    include_summary: bool = True,
) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "alert": "SampleDown",
        "expr": "up == 0",
        "labels": {"severity": severity},
        "annotations": {"summary": "Sample down"} if include_summary else {},
    }
    if include_for:
        rule["for"] = "5m"
    return {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {
            "name": name,
            "namespace": "monitoring",
            "labels": {"role": "alert-rules"},
        },
        "spec": {"groups": [{"name": "sample.rules", "rules": [rule]}]},
    }


class VerifyObservabilityTests(unittest.TestCase):
    def test_real_repository_passes(self) -> None:
        errors = verify_observability(REPO_ROOT)
        self.assertEqual(errors, [])

    def test_valid_synthetic_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            self.assertEqual(verify_observability(root), [])

    def test_catches_missing_substitute_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(
                root / "clusters/apps/dash.yaml",
                _valid_dashboard_cm(substitute_disabled=False),
            )
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(any("substitute: disabled" in e for e in errors), errors)

    def test_catches_panel_grid_overlap_and_duplicate_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            overlapping = [
                {
                    "id": 7,
                    "type": "stat",
                    "title": "P1",
                    "gridPos": {"x": 0, "y": 0, "w": 12, "h": 4},
                },
                {
                    "id": 7,
                    "type": "stat",
                    "title": "P2",
                    "gridPos": {"x": 6, "y": 2, "w": 12, "h": 4},
                },
            ]
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm(panels=overlapping))
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(any("duplicate panel IDs" in e for e in errors), errors)
            self.assertTrue(any("grid overlap" in e for e in errors), errors)

    def test_ignores_multiple_null_or_missing_panel_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panels: list[dict[str, Any]] = [
                {
                    "id": None,
                    "type": "stat",
                    "title": "A",
                    "gridPos": {"x": 0, "y": 0, "w": 12, "h": 4},
                },
                {
                    "id": None,
                    "type": "stat",
                    "title": "B",
                    "gridPos": {"x": 12, "y": 0, "w": 12, "h": 4},
                },
                {
                    "type": "stat",
                    "title": "C",
                    "gridPos": {"x": 0, "y": 4, "w": 12, "h": 4},
                },
            ]
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm(panels=panels))
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertEqual(errors, [])

    def test_catches_null_and_non_integer_grid_pos_without_type_error(self) -> None:
        cases = (
            ("null_coord", {"x": None, "y": 0, "w": 12, "h": 4}),
            ("string_coord", {"x": 0, "y": "bad", "w": 12, "h": 4}),
            ("bool_coord", {"x": 0, "y": 0, "w": True, "h": 4}),
            ("float_coord", {"x": 0, "y": 0, "w": 12, "h": 1.5}),
            ("null_grid_pos", None),
        )
        for case_name, grid_pos in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                panels = [
                    {
                        "id": 1,
                        "type": "stat",
                        "title": "Bad Grid Panel",
                        "gridPos": grid_pos,
                    },
                    {
                        "id": 2,
                        "type": "stat",
                        "title": "Good Panel",
                        "gridPos": {"x": 0, "y": 0, "w": 12, "h": 4},
                    },
                ]
                _write_yaml(
                    root / "clusters/apps/dash.yaml",
                    _valid_dashboard_cm(panels=panels),
                )
                _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
                errors = verify_observability(root)
                self.assertTrue(
                    any("Bad Grid Panel" in e and "gridPos" in e for e in errors),
                    errors,
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            longhorn_dashboard: dict[str, Any] = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "panels": [
                    {
                        "id": 1,
                        "type": "stat",
                        "title": "Bad Longhorn Stat",
                        "gridPos": {"x": 0, "y": None, "w": 4, "h": None},
                    }
                ],
            }
            _write_yaml(
                root / "clusters/apps/longhorn.yaml",
                _valid_dashboard_cm(
                    "longhorn-grafana-dashboard",
                    dashboard=longhorn_dashboard,
                    filename="longhorn.json",
                ),
            )
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(
                any("Bad Longhorn Stat" in e and "gridPos" in e for e in errors),
                errors,
            )

    def test_catches_grafana_scenes_table_crash_patterns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_table = [
                {
                    "id": 1,
                    "type": "table",
                    "title": "Broken Table",
                    "gridPos": {"x": 0, "y": 0, "w": 24, "h": 8},
                    "options": {"footer": {"show": True}},
                    "fieldConfig": {
                        "overrides": [
                            {
                                "matcher": {"id": "byName", "options": "Status"},
                                "properties": [
                                    {
                                        "id": "custom.cellOptions",
                                        "value": {"type": "color-background"},
                                    }
                                ],
                            }
                        ]
                    },
                }
            ]
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm(panels=bad_table))
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(any("reducer list" in e for e in errors), errors)
            self.assertTrue(any("missing 'mode'" in e for e in errors), errors)

    def test_catches_invalid_prometheus_rule_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/alerts.yaml",
                _valid_prometheus_rule(severity="debug", include_for=False, include_summary=False),
            )
            errors = verify_observability(root)
            self.assertTrue(any("missing 'for'" in e for e in errors), errors)
            self.assertTrue(any("invalid severity" in e for e in errors), errors)
            self.assertTrue(any("annotations.summary" in e for e in errors), errors)

    def test_catches_legacy_longhorn_robustness_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panels = [
                {
                    "id": 1,
                    "type": "stat",
                    "title": "Healthy Volumes",
                    "gridPos": {"x": 0, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {
                            "expr": 'count(longhorn_volume_robustness{robustness="healthy"} == 1)'
                        }
                    ],
                },
                {
                    "id": 2,
                    "type": "stat",
                    "title": "Degraded Volumes",
                    "gridPos": {"x": 3, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {
                            "expr": 'count(longhorn_volume_robustness{state="degraded"} == 1)'
                        }
                    ],
                },
                {
                    "id": 3,
                    "type": "stat",
                    "title": "Fault Volumes",
                    "gridPos": {"x": 6, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {
                            "expr": 'count(longhorn_volume_robustness{state="faulted"} == 1)'
                        }
                    ],
                },
                {
                    "id": 4,
                    "type": "timeseries",
                    "title": "Other Metrics",
                    "gridPos": {"x": 0, "y": 5, "w": 12, "h": 6},
                    "targets": [
                        {"expr": "longhorn_node_storage_capacity_bytes"},
                        {"expr": "longhorn_node_storage_usage_bytes"},
                        {"expr": "longhorn_volume_read_throughput"},
                        {"expr": "longhorn_volume_read_iops"},
                        {"expr": "longhorn_volume_read_latency"},
                        {"expr": "longhorn_volume_actual_size_bytes"},
                        {"expr": "longhorn_volume_capacity_bytes"},
                    ],
                },
            ]
            dashboard = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "templating": {
                    "list": [
                        {"name": n}
                        for n in (
                            "datasource",
                            "namespace",
                            "pvc",
                            "pv_name",
                            "recurring_job",
                            "stale_after",
                        )
                    ]
                },
                "panels": panels,
            }
            cm = _valid_dashboard_cm(
                "longhorn-grafana-dashboard",
                dashboard=dashboard,
                filename="longhorn.json",
            )
            _write_yaml(root / "clusters/apps/longhorn-dashboard.yaml", cm)
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(any("legacy 'robustness=' label" in e for e in errors), errors)
            self.assertTrue(any('state="healthy"' in e for e in errors), errors)

    def test_catches_null_templating_and_null_templating_list(self) -> None:
        for case_name, templating_value in (
            ("null_templating", None),
            ("null_templating_list", {"list": None}),
        ):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                generic_dashboard: dict[str, Any] = {
                    "title": "Generic",
                    "templating": templating_value,
                    "panels": [
                        {
                            "id": 1,
                            "type": "stat",
                            "title": "A",
                            "gridPos": {"x": 0, "y": 0, "w": 12, "h": 4},
                        }
                    ],
                }
                longhorn_dashboard: dict[str, Any] = {
                    "title": "Longhorn",
                    "graphTooltip": 1,
                    "refresh": "30s",
                    "templating": templating_value,
                    "panels": [],
                }
                _write_yaml(
                    root / "clusters/apps/generic.yaml",
                    _valid_dashboard_cm("generic-dashboard", dashboard=generic_dashboard),
                )
                _write_yaml(
                    root / "clusters/apps/longhorn.yaml",
                    _valid_dashboard_cm(
                        "longhorn-grafana-dashboard",
                        dashboard=longhorn_dashboard,
                        filename="longhorn.json",
                    ),
                )
                _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())

                errors = verify_observability(root)
                self.assertTrue(
                    any("generic-dashboard" in e and "templating" in e for e in errors),
                    errors,
                )
                self.assertTrue(
                    any("longhorn-grafana-dashboard" in e and "templating" in e for e in errors),
                    errors,
                )

    def test_catches_unmapped_longhorn_volume_inventory_state_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panels = [
                {
                    "id": 1,
                    "type": "stat",
                    "title": "Healthy Volumes",
                    "gridPos": {"x": 0, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="healthy"} == 1)'}
                    ],
                },
                {
                    "id": 2,
                    "type": "stat",
                    "title": "Degraded Volumes",
                    "gridPos": {"x": 3, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="degraded"} == 1)'}
                    ],
                },
                {
                    "id": 3,
                    "type": "stat",
                    "title": "Fault Volumes",
                    "gridPos": {"x": 6, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="faulted"} == 1)'}
                    ],
                },
                {
                    "id": 4,
                    "type": "table",
                    "title": "Volume Inventory & Capacity",
                    "gridPos": {"x": 0, "y": 5, "w": 24, "h": 8},
                    "targets": [
                        {
                            "refId": "robustness",
                            "expr": "max by (pvc_namespace, pvc, volume) "
                            "(longhorn_volume_robustness{pvc_namespace=~\"$namespace\"})",
                        },
                        {
                            "refId": "state",
                            "expr": "max by (pvc_namespace, pvc, volume) "
                            "(longhorn_volume_state{pvc_namespace=~\"$namespace\"})",
                        },
                        {"expr": "longhorn_node_storage_capacity_bytes"},
                        {"expr": "longhorn_node_storage_usage_bytes"},
                        {"expr": "longhorn_volume_read_throughput"},
                        {"expr": "longhorn_volume_read_iops"},
                        {"expr": "longhorn_volume_read_latency"},
                        {"expr": "longhorn_volume_actual_size_bytes"},
                        {"expr": "longhorn_volume_capacity_bytes"},
                    ],
                },
            ]
            dashboard = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "templating": {
                    "list": [
                        {"name": n}
                        for n in (
                            "datasource",
                            "namespace",
                            "pvc",
                            "pv_name",
                            "recurring_job",
                            "stale_after",
                        )
                    ]
                },
                "panels": panels,
            }
            cm = _valid_dashboard_cm(
                "longhorn-grafana-dashboard",
                dashboard=dashboard,
                filename="longhorn.json",
            )
            _write_yaml(root / "clusters/apps/longhorn-dashboard.yaml", cm)
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())

            errors = verify_observability(root)
            self.assertTrue(
                any(
                    "Volume Inventory & Capacity" in e and "longhorn_volume_robustness" in e
                    for e in errors
                ),
                errors,
            )
            self.assertTrue(
                any(
                    "Volume Inventory & Capacity" in e and "longhorn_volume_state" in e
                    for e in errors
                ),
                errors,
            )

    def test_rejects_split_zero_and_one_longhorn_target_expressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panels = [
                {
                    "id": 1,
                    "type": "stat",
                    "title": "Healthy Volumes",
                    "gridPos": {"x": 0, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="healthy"} == 0)'},
                        {"expr": "vector(0) == 1"},
                    ],
                },
                {
                    "id": 2,
                    "type": "stat",
                    "title": "Degraded Volumes",
                    "gridPos": {"x": 3, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="degraded"} == 1)'}
                    ],
                },
                {
                    "id": 3,
                    "type": "stat",
                    "title": "Fault Volumes",
                    "gridPos": {"x": 6, "y": 1, "w": 3, "h": 3},
                    "targets": [
                        {"expr": 'count(longhorn_volume_robustness{state="faulted"} == 1)'}
                    ],
                },
                {
                    "id": 4,
                    "type": "table",
                    "title": "Volume Inventory & Capacity",
                    "gridPos": {"x": 0, "y": 5, "w": 24, "h": 8},
                    "targets": [
                        {
                            "refId": "robustness",
                            "expr": 'longhorn_volume_robustness{state="healthy"} == 0 '
                            'or longhorn_volume_robustness{state="degraded"} == 0 '
                            'or longhorn_volume_robustness{state="faulted"} == 1',
                        },
                        {
                            "refId": "state_a",
                            "expr": 'longhorn_volume_state{state="attached"} == 0',
                        },
                        {
                            "refId": "state_b",
                            "expr": 'longhorn_volume_state{state="detached"} == 1',
                        },
                        {"expr": "longhorn_node_storage_capacity_bytes"},
                        {"expr": "longhorn_node_storage_usage_bytes"},
                        {"expr": "longhorn_volume_read_throughput"},
                        {"expr": "longhorn_volume_read_iops"},
                        {"expr": "longhorn_volume_read_latency"},
                        {"expr": "longhorn_volume_actual_size_bytes"},
                        {"expr": "longhorn_volume_capacity_bytes"},
                    ],
                },
            ]
            dashboard = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "templating": {
                    "list": [
                        {"name": n}
                        for n in (
                            "datasource",
                            "namespace",
                            "pvc",
                            "pv_name",
                            "recurring_job",
                            "stale_after",
                        )
                    ]
                },
                "panels": panels,
            }
            cm = _valid_dashboard_cm(
                "longhorn-grafana-dashboard",
                dashboard=dashboard,
                filename="longhorn.json",
            )
            _write_yaml(root / "clusters/apps/longhorn-dashboard.yaml", cm)
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())

            errors = verify_observability(root)
            self.assertTrue(
                any("Healthy Volumes" in e for e in errors),
                errors,
            )
            self.assertTrue(
                any(
                    "Volume Inventory & Capacity" in e and "longhorn_volume_robustness" in e
                    for e in errors
                ),
                errors,
            )
            self.assertTrue(
                any(
                    "Volume Inventory & Capacity" in e and "longhorn_volume_state" in e
                    for e in errors
                ),
                errors,
            )

    def test_allows_split_valid_inventory_targets_and_rejects_split_eq_per_state(self) -> None:
        base_panels = [
            {
                "id": 1,
                "type": "stat",
                "title": "Healthy Volumes",
                "gridPos": {"x": 0, "y": 1, "w": 3, "h": 3},
                "targets": [{"expr": 'count(longhorn_volume_robustness{state="healthy"} == 1)'}],
            },
            {
                "id": 2,
                "type": "stat",
                "title": "Degraded Volumes",
                "gridPos": {"x": 3, "y": 1, "w": 3, "h": 3},
                "targets": [{"expr": 'count(longhorn_volume_robustness{state="degraded"} == 1)'}],
            },
            {
                "id": 3,
                "type": "stat",
                "title": "Fault Volumes",
                "gridPos": {"x": 6, "y": 1, "w": 3, "h": 3},
                "targets": [{"expr": 'count(longhorn_volume_robustness{state="faulted"} == 1)'}],
            },
        ]
        static_targets = [
            {"expr": "longhorn_node_storage_capacity_bytes"},
            {"expr": "longhorn_node_storage_usage_bytes"},
            {"expr": "longhorn_volume_read_throughput"},
            {"expr": "longhorn_volume_read_iops"},
            {"expr": "longhorn_volume_read_latency"},
            {"expr": "longhorn_volume_actual_size_bytes"},
            {"expr": "longhorn_volume_capacity_bytes"},
        ]

        def _check(inventory_targets: list[dict[str, str]]) -> list[str]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                panels = [
                    *base_panels,
                    {
                        "id": 4,
                        "type": "table",
                        "title": "Volume Inventory & Capacity",
                        "gridPos": {"x": 0, "y": 5, "w": 24, "h": 8},
                        "targets": [*inventory_targets, *static_targets],
                    },
                ]
                dashboard = {
                    "title": "Longhorn",
                    "graphTooltip": 1,
                    "refresh": "30s",
                    "templating": {
                        "list": [
                            {"name": n}
                            for n in (
                                "datasource",
                                "namespace",
                                "pvc",
                                "pv_name",
                                "recurring_job",
                                "stale_after",
                            )
                        ]
                    },
                    "panels": panels,
                }
                cm = _valid_dashboard_cm(
                    "longhorn-grafana-dashboard",
                    dashboard=dashboard,
                    filename="longhorn.json",
                )
                _write_yaml(root / "clusters/apps/longhorn-dashboard.yaml", cm)
                _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
                return verify_observability(root)

        valid_errors = _check(
            [
                {"refId": "r1", "expr": 'longhorn_volume_robustness{state="healthy"} == 1'},
                {"refId": "r2", "expr": 'longhorn_volume_robustness{state="degraded"} == 1'},
                {"refId": "r3", "expr": 'longhorn_volume_robustness{state="faulted"} == 1'},
                {"refId": "s1", "expr": 'longhorn_volume_state{state="attached"} == 1'},
                {"refId": "s2", "expr": 'longhorn_volume_state{state="detached"} == 1'},
            ]
        )
        self.assertFalse(
            any("Volume Inventory & Capacity" in e for e in valid_errors),
            valid_errors,
        )

        split_eq_errors = _check(
            [
                {"refId": "r1", "expr": 'longhorn_volume_robustness{state="healthy"} == 0'},
                {"refId": "r1b", "expr": "vector(0) == 1"},
                {"refId": "r2", "expr": 'longhorn_volume_robustness{state="degraded"} == 1'},
                {"refId": "r3", "expr": 'longhorn_volume_robustness{state="faulted"} == 1'},
                {"refId": "s1", "expr": 'longhorn_volume_state{state="attached"} == 0'},
                {"refId": "s1b", "expr": "vector(0) == 1"},
                {"refId": "s2", "expr": 'longhorn_volume_state{state="detached"} == 1'},
            ]
        )
        self.assertTrue(
            any(
                "Volume Inventory & Capacity" in e and "longhorn_volume_robustness" in e
                for e in split_eq_errors
            ),
            split_eq_errors,
        )
        self.assertTrue(
            any(
                "Volume Inventory & Capacity" in e and "longhorn_volume_state" in e
                for e in split_eq_errors
            ),
            split_eq_errors,
        )

    def test_catches_unpaired_alertmanager_inhibition_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/alerts.yaml",
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PrometheusRule",
                    "metadata": {
                        "name": "longhorn-alert-rules",
                        "namespace": "monitoring",
                        "labels": {"role": "alert-rules"},
                    },
                    "spec": {
                        "groups": [
                            {
                                "name": "longhorn.rules",
                                "rules": [
                                    {
                                        "alert": "LonghornNodeStorageWarning",
                                        "expr": "x > 80",
                                        "for": "5m",
                                        "labels": {"severity": "warning"},
                                        "annotations": {"summary": "warn"},
                                    },
                                    {
                                        "alert": "LonghornNodeStorageCritical",
                                        "expr": "x > 90",
                                        "for": "5m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "crit"},
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
            _write_yaml(
                root / "clusters/operators/kps.yaml",
                {
                    "apiVersion": "helm.toolkit.fluxcd.io/v2",
                    "kind": "HelmRelease",
                    "metadata": {"name": "kube-prometheus-stack", "namespace": "monitoring"},
                    "spec": {
                        "values": {
                            "alertmanager": {
                                "config": {
                                    "inhibit_rules": [
                                        {
                                            "source_matchers": ["severity = critical"],
                                            "target_matchers": ["severity =~ warning|info"],
                                            "equal": ["namespace", "alertname"],
                                        }
                                    ]
                                }
                            }
                        }
                    },
                },
            )
            errors = verify_observability(root)
            self.assertTrue(
                any(
                    "LonghornNodeStorageCritical" in e and "LonghornNodeStorageWarning" in e
                    for e in errors
                ),
                errors,
            )

    def test_catches_unscoped_alertmanager_inhibition_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/alerts.yaml",
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PrometheusRule",
                    "metadata": {
                        "name": "qingping-alert-rules",
                        "namespace": "monitoring",
                        "labels": {"role": "alert-rules"},
                    },
                    "spec": {
                        "groups": [
                            {
                                "name": "qingping.rules",
                                "rules": [
                                    {
                                        "alert": "QingpingHighCO2",
                                        "expr": "x > 1000",
                                        "for": "5m",
                                        "labels": {"severity": "warning"},
                                        "annotations": {"summary": "warn"},
                                    },
                                    {
                                        "alert": "QingpingCriticallyHighCO2",
                                        "expr": "x > 1400",
                                        "for": "3m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "crit"},
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
            _write_yaml(
                root / "clusters/operators/kps.yaml",
                {
                    "apiVersion": "helm.toolkit.fluxcd.io/v2",
                    "kind": "HelmRelease",
                    "metadata": {"name": "kube-prometheus-stack", "namespace": "monitoring"},
                    "spec": {
                        "values": {
                            "alertmanager": {
                                "config": {
                                    "inhibit_rules": [
                                        {
                                            "source_matchers": [
                                                "alertname = QingpingCriticallyHighCO2"
                                            ],
                                            "target_matchers": ["alertname = QingpingHighCO2"],
                                            "equal": ["namespace"],
                                        }
                                    ]
                                }
                            }
                        }
                    },
                },
            )
            errors = verify_observability(root)
            self.assertTrue(
                any("QingpingCriticallyHighCO2" in e and "device_name" in e for e in errors),
                errors,
            )

    def test_catches_longhorn_node_down_missing_absent_and_raw_actual_space(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/longhorn-alerts.yaml",
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PrometheusRule",
                    "metadata": {
                        "name": "longhorn-alert-rules",
                        "namespace": "monitoring",
                        "labels": {"role": "alert-rules"},
                    },
                    "spec": {
                        "groups": [
                            {
                                "name": "longhorn.rules",
                                "rules": [
                                    {
                                        "alert": "LonghornNodeDown",
                                        "expr": (
                                            "(avg(longhorn_node_count_total) or on() vector(0)) - "
                                            '(count(longhorn_node_status{condition="ready"} == 1) '
                                            "or on() vector(0)) > 0"
                                        ),
                                        "for": "5m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "node down"},
                                    },
                                    {
                                        "alert": "LonghornVolumeActualSpaceWarning",
                                        "expr": (
                                            "(longhorn_volume_actual_size_bytes / "
                                            "longhorn_volume_capacity_bytes) * 100 > 85"
                                        ),
                                        "for": "5m",
                                        "labels": {"severity": "warning"},
                                        "annotations": {"summary": "vol warn"},
                                    },
                                    {
                                        "alert": "LonghornVolumeActualSpaceCritical",
                                        "expr": (
                                            "(clamp_min(longhorn_volume_actual_size_bytes "
                                            "- on(namespace, volume) group_left() "
                                            "sum by (namespace, volume) "
                                            "(longhorn_snapshot_actual_size_bytes), 0) / "
                                            "(longhorn_volume_capacity_bytes > 0)) * 100 > 95"
                                        ),
                                        "for": "5m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "vol crit"},
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
            errors = verify_observability(root)
            self.assertTrue(any("LonghornNodeDown" in e and "absent" in e for e in errors), errors)
            self.assertTrue(
                any(
                    "LonghornVolumeActualSpaceWarning" in e
                    and "kubelet_volume_stats_used_bytes" in e
                    for e in errors
                ),
                errors,
            )
            self.assertTrue(
                any(
                    "LonghornVolumeActualSpaceCritical" in e
                    and "longhorn_snapshot_actual_size_bytes" in e
                    for e in errors
                ),
                errors,
            )

    def test_parse_am_matcher_strips_trailing_whitespace(self) -> None:
        self.assertEqual(
            _parse_am_matcher('alertname = "LonghornVolumeFault"   '),
            ("alertname", "=", "LonghornVolumeFault"),
        )
        self.assertEqual(
            _parse_am_matcher("severity = critical  "),
            ("severity", "=", "critical"),
        )

    def test_ignores_kube_prometheus_stack_helmrelease_outside_monitoring_ns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/alerts.yaml",
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PrometheusRule",
                    "metadata": {
                        "name": "qingping-alert-rules",
                        "namespace": "monitoring",
                        "labels": {"role": "alert-rules"},
                    },
                    "spec": {
                        "groups": [
                            {
                                "name": "qingping.rules",
                                "rules": [
                                    {
                                        "alert": "QingpingHighCO2",
                                        "expr": "x > 1000",
                                        "for": "5m",
                                        "labels": {"severity": "warning"},
                                        "annotations": {"summary": "warn"},
                                    },
                                    {
                                        "alert": "QingpingCriticallyHighCO2",
                                        "expr": "x > 1400",
                                        "for": "3m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "crit"},
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
            _write_yaml(
                root / "clusters/other/kps.yaml",
                {
                    "apiVersion": "helm.toolkit.fluxcd.io/v2",
                    "kind": "HelmRelease",
                    "metadata": {"name": "kube-prometheus-stack", "namespace": "other"},
                    "spec": {"values": {"alertmanager": {"config": {"inhibit_rules": []}}}},
                },
            )
            self.assertEqual(verify_observability(root), [])

    def test_catches_invalid_alertmanager_matcher_regex_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm())
            _write_yaml(
                root / "clusters/apps/alerts.yaml",
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PrometheusRule",
                    "metadata": {
                        "name": "qingping-alert-rules",
                        "namespace": "monitoring",
                        "labels": {"role": "alert-rules"},
                    },
                    "spec": {
                        "groups": [
                            {
                                "name": "qingping.rules",
                                "rules": [
                                    {
                                        "alert": "QingpingHighCO2",
                                        "expr": "x > 1000",
                                        "for": "5m",
                                        "labels": {"severity": "warning"},
                                        "annotations": {"summary": "warn"},
                                    },
                                    {
                                        "alert": "QingpingCriticallyHighCO2",
                                        "expr": "x > 1400",
                                        "for": "3m",
                                        "labels": {"severity": "critical"},
                                        "annotations": {"summary": "crit"},
                                    },
                                ],
                            }
                        ]
                    },
                },
            )
            _write_yaml(
                root / "clusters/monitoring/kps.yaml",
                {
                    "apiVersion": "helm.toolkit.fluxcd.io/v2",
                    "kind": "HelmRelease",
                    "metadata": {"name": "kube-prometheus-stack", "namespace": "monitoring"},
                    "spec": {
                        "values": {
                            "alertmanager": {
                                "config": {
                                    "inhibit_rules": [
                                        {
                                            "source_matchers": ["alertname =~ [unclosed"],
                                            "target_matchers": ["severity = warning"],
                                            "equal": ["namespace", "device_name"],
                                        }
                                    ]
                                }
                            }
                        }
                    },
                },
            )
            errors = verify_observability(root)
            self.assertTrue(
                any("invalid matcher regex" in e.lower() for e in errors),
                errors,
            )

    def test_catches_whitespace_formatted_banned_longhorn_scheduling_promql(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dashboard: dict[str, Any] = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "templating": {"list": []},
                "panels": [
                    {
                        "id": 1,
                        "type": "stat",
                        "title": "Schedulable Nodes",
                        "gridPos": {"x": 0, "y": 0, "w": 6, "h": 4},
                        "targets": [
                            {
                                "expr": (
                                    'count( longhorn_node_status{ condition = "allowScheduling" } '
                                    "== 0 )"
                                )
                            }
                        ],
                    }
                ],
            }
            _write_yaml(
                root / "clusters/apps/longhorn.yaml",
                _valid_dashboard_cm(
                    "longhorn-grafana-dashboard",
                    dashboard=dashboard,
                    filename="longhorn.json",
                ),
            )
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(
                any("buggy schedulable nodes" in e for e in errors),
                errors,
            )

    def test_catches_missing_or_non_positive_grid_pos_dimensions(self) -> None:
        cases = (
            ("missing_w", {"x": 0, "y": 0, "h": 4}),
            ("missing_h", {"x": 0, "y": 0, "w": 6}),
            ("zero_w", {"x": 0, "y": 0, "w": 0, "h": 4}),
            ("negative_h", {"x": 0, "y": 0, "w": 6, "h": -2}),
        )
        for case_name, grid_pos in cases:
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                panels = [
                    {
                        "id": 1,
                        "type": "stat",
                        "title": "Bad Dim Panel",
                        "gridPos": grid_pos,
                    }
                ]
                _write_yaml(
                    root / "clusters/apps/dash.yaml",
                    _valid_dashboard_cm(panels=panels),
                )
                _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
                errors = verify_observability(root)
                self.assertTrue(
                    any("Bad Dim Panel" in e and "gridPos" in e for e in errors),
                    errors,
                )

    def test_guards_against_unhashable_panel_ids_and_templating_var_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            panels: list[dict[str, Any]] = [
                {
                    "id": {"nested": 1},
                    "type": "stat",
                    "title": "Dict Id Panel",
                    "gridPos": {"x": 0, "y": 0, "w": 6, "h": 4},
                },
                {
                    "id": [2],
                    "type": "stat",
                    "title": "List Id Panel",
                    "gridPos": {"x": 6, "y": 0, "w": 6, "h": 4},
                },
            ]
            longhorn_dashboard: dict[str, Any] = {
                "title": "Longhorn",
                "graphTooltip": 1,
                "refresh": "30s",
                "templating": {"list": [{"name": ["bad"]}, {"name": {"also": "bad"}}]},
                "panels": [],
            }
            _write_yaml(root / "clusters/apps/dash.yaml", _valid_dashboard_cm(panels=panels))
            _write_yaml(
                root / "clusters/apps/longhorn.yaml",
                _valid_dashboard_cm(
                    "longhorn-grafana-dashboard",
                    dashboard=longhorn_dashboard,
                    filename="longhorn.json",
                ),
            )
            _write_yaml(root / "clusters/apps/alerts.yaml", _valid_prometheus_rule())
            errors = verify_observability(root)
            self.assertTrue(any("unhashable id" in e.lower() for e in errors), errors)
            self.assertTrue(any("non-string name" in e.lower() for e in errors), errors)


if __name__ == "__main__":
    unittest.main()
