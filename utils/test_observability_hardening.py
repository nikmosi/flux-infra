#!/usr/bin/env python3
"""Contract tests for observability availability and security hardening."""

from __future__ import annotations

import unittest
from typing import Any

from manifest_test_helpers import APPS_DIR, CLUSTER_ROOT, OPERATORS_DIR, load_doc

GRAFANA_ADMIN_SECRET = CLUSTER_ROOT / "secrets" / "grafana-admin.enc.yaml"
GRAFANA_ADMIN_SECRET_NAME = "grafana-admin"
GRAFANA_ADMIN_USER_KEY = "admin-user"
GRAFANA_ADMIN_PASSWORD_KEY = "admin-password"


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


if __name__ == "__main__":
    unittest.main()
