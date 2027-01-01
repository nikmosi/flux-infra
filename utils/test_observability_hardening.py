#!/usr/bin/env python3
"""Contract tests for observability availability and security hardening."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
APPS_ROOT = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps"


def _load_helm_release(filename: str, name: str) -> dict[str, Any]:
    path = APPS_ROOT / filename
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        meta = doc.get("metadata")
        if doc.get("kind") == "HelmRelease" and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"HelmRelease/{name} not found in {path}")


class ObservabilityHardeningTests(unittest.TestCase):
    def test_prometheus_prefers_acemagic_via_soft_node_affinity(self) -> None:
        hr = _load_helm_release("kube-prometheus-stack.yaml", "kube-prometheus-stack")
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
        hr = _load_helm_release("loki.yaml", "loki")
        ingress: dict[str, Any] = hr["spec"]["values"].get("ingress", {})
        self.assertIs(
            ingress.get("enabled"),
            False,
            "Loki external ingress must be disabled since all consumers are in-cluster",
        )
        self.assertNotIn("hosts", ingress)
        self.assertNotIn("tls", ingress)

    def test_goldilocks_disables_vpa_admission_controller(self) -> None:
        hr = _load_helm_release("goldilocks.yaml", "goldilocks")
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


if __name__ == "__main__":
    unittest.main()
