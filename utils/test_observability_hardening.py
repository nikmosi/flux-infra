#!/usr/bin/env python3
"""Contract tests for observability availability and security hardening."""

from __future__ import annotations

import re
import unittest
from typing import Any

from manifest_test_helpers import APPS_DIR, CLUSTER_ROOT, OPERATORS_DIR, load_doc

GRAFANA_ADMIN_SECRET = CLUSTER_ROOT / "secrets" / "grafana-admin.enc.yaml"
GRAFANA_ADMIN_SECRET_NAME = "grafana-admin"
GRAFANA_ADMIN_USER_KEY = "admin-user"
GRAFANA_ADMIN_PASSWORD_KEY = "admin-password"


def _parse_am_matcher(raw: str) -> tuple[str, str, str]:
    match = re.fullmatch(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*(.*)\s*', raw)
    if not match:
        raise AssertionError(f"Invalid Alertmanager matcher syntax: {raw!r}")
    name, op, value = match.groups()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    return name, op, value


def _labels_match_all(labels: dict[str, str], matchers: list[str]) -> bool:
    for raw in matchers:
        name, op, expected = _parse_am_matcher(raw)
        actual = labels.get(name, "")
        if op == "=" and actual != expected:
            return False
        if op == "!=" and actual == expected:
            return False
        if op == "=~" and re.fullmatch(expected, actual) is None:
            return False
        if op == "!~" and re.fullmatch(expected, actual) is not None:
            return False
    return True


def _is_inhibited(
    source: dict[str, str],
    target: dict[str, str],
    inhibit_rules: list[dict[str, Any]],
) -> bool:
    for rule in inhibit_rules:
        if not isinstance(rule, dict):
            continue
        src_matchers = rule.get("source_matchers") or []
        tgt_matchers = rule.get("target_matchers") or []
        equal = rule.get("equal") or []
        if not _labels_match_all(source, src_matchers):
            continue
        if not _labels_match_all(target, tgt_matchers):
            continue
        if all(
            lbl in source and lbl in target and source[lbl] == target[lbl]
            for lbl in equal
        ):
            return True
    return False


class ObservabilityHardeningTests(unittest.TestCase):
    def test_prometheus_prefers_acemagic_via_soft_node_affinity(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        prom_spec: dict[str, Any] = hr["spec"]["values"]["prometheus"]["prometheusSpec"]

        node_selector = prom_spec.get("nodeSelector", {})
        self.assertEqual(node_selector.get("kubernetes.io/os"), "linux")
        self.assertNotIn(
            "kubernetes.io/hostname",
            node_selector,
            "Prometheus must not hard-pin kubernetes.io/hostname in nodeSelector",
        )

        preferred = (
            prom_spec.get("affinity", {})
            .get("nodeAffinity", {})
            .get("preferredDuringSchedulingIgnoredDuringExecution", [])
        )
        self.assertIsInstance(preferred, list)
        self.assertTrue(preferred, "Prometheus must define preferred nodeAffinity for acemagic")

        has_acemagic_pref = any(
            isinstance(term, dict)
            and isinstance(term.get("weight"), int)
            and term["weight"] > 0
            and any(
                expr.get("key") == "kubernetes.io/hostname"
                and expr.get("operator") == "In"
                and "acemagic" in (expr.get("values") or [])
                for expr in term.get("preference", {}).get("matchExpressions", [])
                if isinstance(expr, dict)
            )
            for term in preferred
        )
        self.assertTrue(
            has_acemagic_pref,
            "Prometheus preferredDuringSchedulingIgnoredDuringExecution must prefer acemagic",
        )

    def test_loki_disables_external_ingress(self) -> None:
        hr = load_doc(APPS_DIR / "loki.yaml", "HelmRelease", "loki")
        ingress: dict[str, Any] = hr["spec"]["values"].get("ingress", {})
        self.assertIs(
            ingress.get("enabled"),
            False,
            "Loki external ingress must be disabled since all consumers are in-cluster",
        )
        self.assertNotIn("hosts", ingress)
        self.assertNotIn("tls", ingress)

    def test_goldilocks_disables_vpa_admission_controller(self) -> None:
        hr = load_doc(APPS_DIR / "goldilocks.yaml", "HelmRelease", "goldilocks")
        vpa: dict[str, Any] = hr["spec"]["values"]["vpa"]
        admission_controller: dict[str, Any] = vpa.get("admissionController", {})
        self.assertIs(
            admission_controller.get("enabled"),
            False,
            "Goldilocks must disable vpa.admissionController in recommendation-only mode",
        )
        self.assertNotIn(
            "resources",
            admission_controller,
            "Disabled vpa.admissionController must not carry unused resources config",
        )

    def test_grafana_uses_sops_encrypted_admin_secret(self) -> None:
        self.assertTrue(GRAFANA_ADMIN_SECRET.exists(), f"missing {GRAFANA_ADMIN_SECRET}")
        secret = load_doc(GRAFANA_ADMIN_SECRET, "Secret", GRAFANA_ADMIN_SECRET_NAME)
        self.assertEqual(secret["metadata"]["namespace"], "monitoring")
        self.assertEqual(secret.get("type"), "Opaque")
        self.assertIn("sops", secret, "grafana-admin.enc.yaml must contain SOPS metadata")

        entries: dict[str, Any] = {}
        for field in ("data", "stringData"):
            block = secret.get(field)
            if isinstance(block, dict):
                entries.update(block)

        for key in (GRAFANA_ADMIN_USER_KEY, GRAFANA_ADMIN_PASSWORD_KEY):
            self.assertIn(key, entries, f"grafana-admin.enc.yaml missing key {key!r}")
            self.assertTrue(
                str(entries[key]).startswith("ENC["),
                f"grafana-admin.enc.yaml key {key!r} must be SOPS-encrypted",
            )

        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        grafana: dict[str, Any] = hr["spec"]["values"]["grafana"]
        self.assertEqual(
            grafana.get("admin"),
            {
                "existingSecret": GRAFANA_ADMIN_SECRET_NAME,
                "userKey": GRAFANA_ADMIN_USER_KEY,
                "passwordKey": GRAFANA_ADMIN_PASSWORD_KEY,
            },
        )
        self.assertNotIn("adminPassword", grafana)
        self.assertNotIn("adminUser", grafana)

    def test_alertmanager_inhibits_longhorn_and_qingping_warning_pairs(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        inhibit_rules: list[dict[str, Any]] = hr["spec"]["values"]["alertmanager"]["config"].get(
            "inhibit_rules", []
        )

        pairs: list[tuple[str, str, dict[str, str], dict[str, str]]] = [
            (
                "LonghornVolumeActualSpaceCritical",
                "LonghornVolumeActualSpaceWarning",
                {"namespace": "longhorn-system", "volume": "pvc-1"},
                {"namespace": "longhorn-system", "volume": "pvc-2"},
            ),
            (
                "LonghornDiskStorageCritical",
                "LonghornDiskStorageWarning",
                {"namespace": "longhorn-system", "node": "acemagic", "disk": "disk-a"},
                {"namespace": "longhorn-system", "node": "acemagic", "disk": "disk-b"},
            ),
            (
                "LonghornNodeStorageCritical",
                "LonghornNodeStorageWarning",
                {"namespace": "longhorn-system", "node": "acemagic"},
                {"namespace": "longhorn-system", "node": "dns"},
            ),
            (
                "LonghornVolumeFault",
                "LonghornVolumeDegraded",
                {"namespace": "longhorn-system", "volume": "pvc-1"},
                {"namespace": "longhorn-system", "volume": "pvc-2"},
            ),
            (
                "QingpingCriticallyHighCO2",
                "QingpingHighCO2",
                {"namespace": "apps", "device_name": "Living Room"},
                {"namespace": "apps", "device_name": "Bedroom"},
            ),
            (
                "QingpingCriticalPM25",
                "QingpingHighPM25",
                {"namespace": "apps", "device_name": "Living Room"},
                {"namespace": "apps", "device_name": "Bedroom"},
            ),
            (
                "QingpingBatteryCritical",
                "QingpingBatteryLow",
                {"namespace": "apps", "device_name": "Living Room"},
                {"namespace": "apps", "device_name": "Bedroom"},
            ),
        ]

        for crit_name, warn_name, same_labels, other_labels in pairs:
            source = {"alertname": crit_name, "severity": "critical", **same_labels}
            target_same = {"alertname": warn_name, "severity": "warning", **same_labels}
            target_other = {"alertname": warn_name, "severity": "warning", **other_labels}
            self.assertTrue(
                _is_inhibited(source, target_same, inhibit_rules),
                f"{crit_name} must inhibit {warn_name} for matching labels {same_labels}",
            )
            self.assertFalse(
                _is_inhibited(source, target_other, inhibit_rules),
                f"{crit_name} must NOT inhibit {warn_name} for different labels {other_labels}",
            )

    def test_longhorn_node_down_covers_absent_metrics(self) -> None:
        prom_rule = load_doc(
            APPS_DIR / "longhorn-alerts.yaml",
            "PrometheusRule",
            "longhorn-alert-rules",
        )
        rules = {
            str(rule["alert"]): rule
            for group in (prom_rule.get("spec") or {}).get("groups") or []
            for rule in group.get("rules") or []
            if isinstance(rule, dict) and "alert" in rule
        }
        expr = " ".join(str(rules["LonghornNodeDown"]["expr"]).split())
        self.assertIn("absent(longhorn_node_count_total)", expr)
        self.assertRegex(
            expr,
            r'max\(\s*absent\(longhorn_node_status\{condition="ready"\}\)\s*\)',
        )

    def test_longhorn_volume_actual_space_alerts_subtract_snapshots(self) -> None:
        prom_rule = load_doc(
            APPS_DIR / "longhorn-alerts.yaml",
            "PrometheusRule",
            "longhorn-alert-rules",
        )
        rules = {
            str(rule["alert"]): rule
            for group in (prom_rule.get("spec") or {}).get("groups") or []
            for rule in group.get("rules") or []
            if isinstance(rule, dict) and "alert" in rule
        }
        for alert_name, threshold in (
            ("LonghornVolumeActualSpaceWarning", "> 85"),
            ("LonghornVolumeActualSpaceCritical", "> 95"),
        ):
            expr = " ".join(str(rules[alert_name]["expr"]).split())
            self.assertIn("longhorn_snapshot_actual_size_bytes", expr, alert_name)
            self.assertIn("group_left()", expr, alert_name)
            self.assertIn("clamp_min(", expr, alert_name)
            self.assertIn("longhorn_volume_capacity_bytes > 0", expr, alert_name)
            self.assertIn("0 * max by (namespace, volume)", expr, alert_name)
            self.assertTrue(expr.endswith(threshold), f"{alert_name}: {expr!r}")


if __name__ == "__main__":
    unittest.main()
