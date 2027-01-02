#!/usr/bin/env python3
"""Contract tests for observability availability and security hardening."""

from __future__ import annotations

import re
import unittest
from typing import Any

from manifest_test_helpers import APPS_DIR, CLUSTER_ROOT, OPERATORS_DIR, load_doc
from verify_observability import (
    ALERT_INHIBITION_PAIRS,
    _labels_match_am_matchers,
)

GRAFANA_ADMIN_SECRET = CLUSTER_ROOT / "secrets" / "grafana-admin.enc.yaml"
GRAFANA_ADMIN_SECRET_NAME = "grafana-admin"
GRAFANA_ADMIN_USER_KEY = "admin-user"
GRAFANA_ADMIN_PASSWORD_KEY = "admin-password"

PINNED_PYTHON_ALPINE_RE = re.compile(
    r"^python:\d+\.\d+\.\d+-alpine\d+\.\d+@sha256:[0-9a-f]{64}$"
)


def _extra_manifest(hr: dict[str, Any], kind: str, name: str) -> dict[str, Any]:
    for item in hr["spec"]["values"].get("extraManifests", []):
        meta = item.get("metadata") if isinstance(item, dict) else None
        if (
            isinstance(item, dict)
            and item.get("kind") == kind
            and isinstance(meta, dict)
            and meta.get("name") == name
        ):
            return item
    raise AssertionError(f"extraManifest {kind}/{name} not found in HelmRelease")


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
        if not _labels_match_am_matchers(source, src_matchers):
            continue
        if not _labels_match_am_matchers(target, tgt_matchers):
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

    def test_alertmanager_ntfy_adapter_pins_image_digest_and_pull_policy(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        deploy = _extra_manifest(hr, "Deployment", "alertmanager-ntfy-adapter")
        container = next(
            c for c in deploy["spec"]["template"]["spec"]["containers"] if c["name"] == "adapter"
        )
        self.assertRegex(
            container.get("image", ""),
            PINNED_PYTHON_ALPINE_RE,
            "alertmanager-ntfy-adapter image must pin an exact patch tag and sha256 digest",
        )
        self.assertEqual(container.get("imagePullPolicy"), "IfNotPresent")

    def test_alertmanager_ntfy_adapter_reloads_on_configmap_change(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        cm = _extra_manifest(hr, "ConfigMap", "alertmanager-ntfy-adapter")
        for key, value in cm.get("data", {}).items():
            self.assertNotIn(
                "{{",
                str(value),
                f"ConfigMap key {key!r} must not contain unescaped Helm template delimiters",
            )
            self.assertNotIn(
                "}}",
                str(value),
                f"ConfigMap key {key!r} must not contain unescaped Helm template delimiters",
            )

        deploy = _extra_manifest(hr, "Deployment", "alertmanager-ntfy-adapter")
        annotations = deploy["spec"]["template"]["metadata"].get("annotations", {})
        checksum = annotations.get("checksum/config", "")
        self.assertIsInstance(checksum, str)
        self.assertIn("alertmanager-ntfy-adapter", checksum)
        self.assertIn("ConfigMap", checksum)
        self.assertIn("sha256sum", checksum)
        self.assertIn(".data", checksum)
        self.assertRegex(
            checksum,
            r'\{\{\s*if kindIs "map" \.\s*\}\}\{\{\s*if and\s+\(eq \.kind "ConfigMap"\)',
            "checksum/config must nest kindIs map guard because Go template 'and' "
            "does not short-circuit",
        )

    def test_grafana_sidecars_probe_distinct_healthz_endpoints(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        sidecar: dict[str, Any] = hr["spec"]["values"]["grafana"]["sidecar"]
        dash_port = sidecar.get("dashboards", {}).get("env", {}).get("HEALTH_PORT")
        ds_port = sidecar.get("datasources", {}).get("env", {}).get("HEALTH_PORT")

        self.assertIsInstance(dash_port, str)
        self.assertIsInstance(ds_port, str)
        self.assertNotEqual(
            dash_port,
            ds_port,
            "Grafana dashboard and datasource sidecars share a pod network namespace "
            "and must bind distinct HEALTH_PORT values",
        )
        for port in (dash_port, ds_port):
            self.assertTrue(port.isdigit(), f"HEALTH_PORT must be numeric, got {port!r}")
            self.assertTrue(
                1024 <= int(port) <= 65535,
                f"HEALTH_PORT must be an unprivileged port, got {port!r}",
            )

        for probe_name in ("readinessProbe", "livenessProbe"):
            probe = sidecar.get(probe_name)
            assert isinstance(probe, dict), f"sidecar.{probe_name} must be configured"
            cmd = probe.get("exec", {}).get("command", [])
            cmd_text = " ".join(str(part) for part in cmd)
            self.assertNotIn("/proc/1", cmd_text, f"sidecar.{probe_name} must not check /proc/1")
            self.assertNotIn("test -d", cmd_text, f"sidecar.{probe_name} must not run test -d")
            self.assertIn("/healthz", cmd_text, f"sidecar.{probe_name} must probe /healthz")
            self.assertIn(
                "HEALTH_PORT",
                cmd_text,
                f"sidecar.{probe_name} must read per-sidecar HEALTH_PORT",
            )

        self.assertGreaterEqual(
            sidecar["livenessProbe"].get("initialDelaySeconds", 0),
            30,
            "livenessProbe must tolerate initial sidecar-reload wait against Grafana",
        )

    def test_alertmanager_inhibits_longhorn_and_qingping_warning_pairs(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "kube-prometheus-stack.yaml",
            "HelmRelease",
            "kube-prometheus-stack",
        )
        inhibit_rules: list[dict[str, Any]] = hr["spec"]["values"]["alertmanager"]["config"].get(
            "inhibit_rules", []
        )

        sample_values: dict[str, tuple[str, str]] = {
            "namespace": ("longhorn-system", "apps"),
            "volume": ("pvc-1", "pvc-2"),
            "node": ("acemagic", "dns"),
            "disk": ("disk-a", "disk-b"),
            "device_name": ("Living Room", "Bedroom"),
        }

        for crit_name, warn_name, required_equal in ALERT_INHIBITION_PAIRS:
            same_labels = {lbl: sample_values[lbl][0] for lbl in required_equal}
            other_labels = {
                lbl: (
                    sample_values[lbl][1]
                    if lbl == required_equal[-1]
                    else sample_values[lbl][0]
                )
                for lbl in required_equal
            }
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
        desc = str((rules["LonghornNodeDown"].get("annotations") or {}).get("description", ""))
        self.assertNotRegex(
            desc,
            r"^\{\{\s*\$value\s*\}\}\s+Longhorn",
            "LonghornNodeDown description must not present $value as node count "
            "because absent() branches emit 1",
        )

    def test_longhorn_volume_actual_space_alerts_measure_filesystem_usage(self) -> None:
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
            self.assertNotIn("longhorn_snapshot_actual_size_bytes", expr, alert_name)
            self.assertIn("kubelet_volume_stats_used_bytes", expr, alert_name)
            self.assertIn("kubelet_volume_stats_available_bytes", expr, alert_name)
            self.assertIn("longhorn_volume_capacity_bytes", expr, alert_name)
            self.assertIn("group_right()", expr, alert_name)
            for lbl in ("namespace", "volume", "pvc", "pvc_namespace", "node"):
                self.assertIn(lbl, expr, f"{alert_name} must preserve label {lbl!r}")
            self.assertIn(threshold, expr, f"{alert_name}: {expr!r}")

    def test_longhorn_allows_prometheus_metrics_scraping(self) -> None:
        hr = load_doc(OPERATORS_DIR / "longhorn.yaml", "HelmRelease", "longhorn")
        sources = hr["spec"]["values"].get("networkPolicies", {}).get("metricsScrapeSources")
        self.assertIsInstance(
            sources,
            list,
            "Longhorn must configure networkPolicies.metricsScrapeSources",
        )
        self.assertTrue(
            sources,
            "Longhorn networkPolicies.metricsScrapeSources must not be empty",
        )
        for entry in sources:
            self.assertIsInstance(entry, dict)
            self.assertTrue(
                entry.get("namespaceSelector"),
                "metricsScrapeSources entry must scope namespaceSelector "
                "(TCP/9500 also serves the Longhorn Manager REST API)",
            )
            self.assertTrue(
                entry.get("podSelector"),
                "metricsScrapeSources entry must scope podSelector "
                "(TCP/9500 also serves the Longhorn Manager REST API)",
            )
        expected_prometheus_peer = {
            "namespaceSelector": {
                "matchLabels": {"kubernetes.io/metadata.name": "monitoring"},
            },
            "podSelector": {
                "matchLabels": {
                    "app.kubernetes.io/name": "prometheus",
                    "app.kubernetes.io/instance": "kube-prometheus-stack-prometheus",
                },
            },
        }
        self.assertIn(
            expected_prometheus_peer,
            sources,
            "Longhorn metricsScrapeSources must allow kube-prometheus-stack-prometheus",
        )


if __name__ == "__main__":
    unittest.main()
