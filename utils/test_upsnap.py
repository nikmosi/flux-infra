#!/usr/bin/env python3
"""Contract tests for upsnap-proxy health checks and node routing."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

from manifest_test_helpers import load_doc

REPO_ROOT = Path(__file__).resolve().parent.parent
UPSNAP_MANIFEST = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps" / "upsnap.yaml"


class UpsnapProxyTests(unittest.TestCase):
    def test_upsnap_proxy_nginx_exposes_local_healthz_endpoint(self) -> None:
        cm = load_doc(UPSNAP_MANIFEST, "ConfigMap", "upsnap-proxy-nginx")
        conf: str = cm["data"]["default.conf.template"]

        match = re.search(r"location\s*=\s*/healthz\s*\{([^}]*)\}", conf, re.DOTALL)
        self.assertIsNotNone(match, "nginx config must define an exact /healthz location")
        assert match is not None
        block = match.group(1)
        self.assertIn("return 200", block)
        self.assertNotIn("proxy_pass", block)

    def test_upsnap_proxy_decouples_liveness_from_upstream_readiness(self) -> None:
        workload = load_doc(UPSNAP_MANIFEST, "DaemonSet", "upsnap-proxy")
        containers: list[dict[str, Any]] = workload["spec"]["template"]["spec"]["containers"]
        nginx = next(c for c in containers if c["name"] == "nginx")

        self.assertEqual(nginx["livenessProbe"]["httpGet"]["path"], "/healthz")
        self.assertEqual(nginx["livenessProbe"]["httpGet"]["port"], 8080)
        self.assertEqual(nginx["readinessProbe"]["httpGet"]["path"], "/api/health")
        self.assertEqual(nginx["readinessProbe"]["httpGet"]["port"], 8080)

        for meta in (workload["metadata"], workload["spec"]["template"]["metadata"]):
            ignore = meta.get("annotations", {}).get("kube-score/ignore", "")
            self.assertNotIn("pod-probes-identical", ignore)

    def test_upsnap_proxy_runs_as_daemonset_without_stale_node_pinning(self) -> None:
        daemonset = load_doc(UPSNAP_MANIFEST, "DaemonSet", "upsnap-proxy")
        self.assertNotIn("replicas", daemonset["spec"])
        pod_spec: dict[str, Any] = daemonset["spec"]["template"]["spec"]
        self.assertNotIn("affinity", pod_spec)

        service = load_doc(UPSNAP_MANIFEST, "Service", "upsnap")
        self.assertEqual(
            service["spec"]["selector"],
            {"app.kubernetes.io/name": "upsnap-proxy"},
        )


if __name__ == "__main__":
    unittest.main()
