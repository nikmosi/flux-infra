#!/usr/bin/env python3
"""Contract tests for Flux cold-bootstrap stage ordering and ownership."""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any

from manifest_test_helpers import CLUSTER_ROOT, REPO_ROOT, load_docs, render_kustomize

STAGES_FILE = CLUSTER_ROOT / "kustomizations" / "stages.yaml"

TRAEFIK_CR_KINDS = {"Middleware", "TLSOption", "IngressRoute"}
EXPECTED_CLUSTER_TRAEFIK_CRS = {
    ("Middleware", "security", "forwardauth-authelia-cookie"),
    ("Middleware", "longhorn-system", "longhorn-buffering"),
    ("Middleware", "monitoring", "prometheus-remote-write-basic-auth"),
    ("TLSOption", "networking", "mtls-strict"),
    ("IngressRoute", "flux-system", "flux-web-ui"),
}
PLATFORM_OPERATOR_RELEASES = {
    ("database", "cnpg"),
    ("database", "plugin-barman-cloud"),
    ("longhorn-system", "longhorn"),
    ("monitoring", "kube-prometheus-stack"),
}
PLATFORM_OPERATOR_CR_KINDS = {
    "Cluster",
    "Database",
    "DatabaseRole",
    "ObjectStore",
    "ScheduledBackup",
    "BackupTarget",
    "RecurringJob",
    "PrometheusRule",
    "ServiceMonitor",
    "PodMonitor",
    "IngressRoute",
}

_DURATION_PART_RE = re.compile(r"(\d+)(h|m|s)")


def _parse_go_duration_seconds(raw: str) -> int:
    pos = 0
    total = 0
    for match in _DURATION_PART_RE.finditer(raw):
        if match.start() != pos:
            raise ValueError(f"Unsupported duration format: {raw!r}")
        value = int(match.group(1))
        unit = match.group(2)
        total += value * {"h": 3600, "m": 60, "s": 1}[unit]
        pos = match.end()
    if pos != len(raw) or not raw:
        raise ValueError(f"Unsupported duration format: {raw!r}")
    return total


def _load_stages() -> dict[str, dict[str, Any]]:
    docs = [
        doc
        for doc in load_docs(STAGES_FILE)
        if doc.get("kind") == "Kustomization"
        and str(doc.get("apiVersion", "")).startswith("kustomize.toolkit.fluxcd.io/")
    ]
    return {str(doc["metadata"]["name"]): doc for doc in docs}


def _depends_on(stage: dict[str, Any]) -> set[str]:
    deps = stage.get("spec", {}).get("dependsOn") or []
    return {str(dep["name"]) for dep in deps}


def _stage_path(stage: dict[str, Any]) -> Path:
    return REPO_ROOT / str(stage["spec"]["path"]).lstrip("./")


def _helm_releases(docs: tuple[dict[str, Any], ...]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (str(doc["metadata"]["namespace"]), str(doc["metadata"]["name"])): doc
        for doc in docs
        if doc.get("kind") == "HelmRelease"
    }


class FluxColdBootstrapTests(unittest.TestCase):
    def test_stage_dependency_graph_is_valid_and_acyclic(self) -> None:
        stages = _load_stages()
        for name, stage in stages.items():
            for dep in _depends_on(stage):
                self.assertIn(dep, stages, f"stage {name!r} depends on unknown stage {dep!r}")

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node: str) -> None:
            if node in visited:
                return
            self.assertNotIn(node, visiting, f"dependency cycle detected at {node!r}")
            visiting.add(node)
            for dep in _depends_on(stages[node]):
                visit(dep)
            visiting.remove(node)
            visited.add(node)

        for name in stages:
            visit(name)

    def test_infrastructure_timeout_accommodates_traefik_retries(self) -> None:
        stages = _load_stages()
        timeout_raw = str(stages["infrastructure"]["spec"]["timeout"])
        self.assertGreaterEqual(
            _parse_go_duration_seconds(timeout_raw),
            600,
            f"infrastructure timeout {timeout_raw!r} must be at least 10m0s",
        )

    def test_apps_timeout_allows_cold_bootstrap(self) -> None:
        stages = _load_stages()
        timeout_raw = str(stages["apps"]["spec"]["timeout"])
        self.assertGreaterEqual(
            _parse_go_duration_seconds(timeout_raw),
            900,
            f"apps timeout {timeout_raw!r} must be at least 15m0s",
        )

    def test_traefik_helmrepository_available_before_infrastructure(self) -> None:
        stages = _load_stages()
        infra = stages["infrastructure"]
        infra_docs = render_kustomize(_stage_path(infra))
        has_traefik_repo = any(
            doc.get("kind") == "HelmRepository"
            and doc.get("metadata", {}).get("name") == "traefik"
            for doc in infra_docs
        )
        depends_on_sources = "sources" in _depends_on(infra)
        self.assertTrue(
            has_traefik_repo or depends_on_sources,
            "Traefik HelmRepository must be co-located in infrastructure "
            "or gated by dependsOn: [sources]",
        )

    def test_infrastructure_stage_contains_no_traefik_custom_resources(self) -> None:
        stages = _load_stages()
        infra_docs = render_kustomize(_stage_path(stages["infrastructure"]))
        leaked = [
            (doc.get("kind"), doc.get("metadata", {}).get("name"))
            for doc in infra_docs
            if str(doc.get("apiVersion", "")).startswith("traefik.io/")
            or doc.get("kind") in TRAEFIK_CR_KINDS
        ]
        self.assertEqual(
            leaked,
            [],
            f"infrastructure stage must not contain Traefik CRs (CRD deadlock): {leaked}",
        )

    def test_traefik_custom_resources_live_in_stage_depending_on_infra_and_secrets(self) -> None:
        stages = _load_stages()
        found: set[tuple[str, str, str]] = set()
        traefik_stages: list[str] = []

        for name, stage in stages.items():
            if name == "apps":
                continue
            source_name = stage.get("spec", {}).get("sourceRef", {}).get("name", "flux-system")
            if source_name != "flux-system":
                continue
            stage_path = _stage_path(stage)
            if not (stage_path / "kustomization.yaml").exists():
                continue
            docs = render_kustomize(stage_path)
            stage_crs = {
                (
                    str(doc.get("kind")),
                    str(doc.get("metadata", {}).get("namespace", "")),
                    str(doc.get("metadata", {}).get("name", "")),
                )
                for doc in docs
                if str(doc.get("apiVersion", "")).startswith("traefik.io/")
                and doc.get("kind") in TRAEFIK_CR_KINDS
            }
            if stage_crs:
                traefik_stages.append(name)
                deps = _depends_on(stage)
                self.assertTrue(
                    {"infrastructure", "secrets"}.issubset(deps),
                    f"stage {name!r} with Traefik CRs must depend on infrastructure and secrets "
                    f"(got {sorted(deps)})",
                )
                found.update(stage_crs)

        self.assertEqual(
            found,
            EXPECTED_CLUSTER_TRAEFIK_CRS,
            f"missing or unexpected cluster Traefik CRs in non-app stages: {found}",
        )
        apps_deps = _depends_on(stages["apps"])
        for stage_name in traefik_stages:
            self.assertIn(
                stage_name,
                apps_deps,
                f"apps stage should depend on {stage_name!r}",
            )

    def test_flux_instance_is_wired_into_root_kustomization(self) -> None:
        root_docs = render_kustomize(CLUSTER_ROOT)
        flux_instances = [
            doc.get("metadata", {}).get("name")
            for doc in root_docs
            if doc.get("kind") == "FluxInstance"
            and str(doc.get("apiVersion", "")).startswith("fluxcd.controlplane.io/")
        ]
        self.assertEqual(
            flux_instances,
            ["flux"],
            "FluxInstance/flux must be rendered by root clusters/my-cluster/kustomization.yaml",
        )

    def test_cert_manager_configs_waits_for_readiness_before_downstream_stages(self) -> None:
        stages = _load_stages()
        self.assertIn("cert-manager-configs", stages)
        cert_configs = stages["cert-manager-configs"]
        spec = cert_configs["spec"]

        self.assertIs(spec.get("wait"), True)
        self.assertGreaterEqual(
            _parse_go_duration_seconds(str(spec["timeout"])),
            600,
            f"cert-manager-configs timeout {spec.get('timeout')!r} must be at least 10m0s",
        )
        self.assertTrue(
            {"releases", "secrets"}.issubset(_depends_on(cert_configs)),
            "cert-manager-configs missing required stage dependencies: "
            f"{sorted(_depends_on(cert_configs))}",
        )
        for downstream in ("platform-operators", "apps"):
            self.assertIn(
                "cert-manager-configs",
                _depends_on(stages[downstream]),
                f"{downstream} stage must depend on cert-manager-configs",
            )

    def test_platform_operators_stage_reconciles_before_apps(self) -> None:
        stages = _load_stages()
        self.assertIn("platform-operators", stages)
        operators = stages["platform-operators"]
        spec = operators["spec"]

        self.assertEqual(spec["path"], "./clusters/my-cluster/releases/operators")
        self.assertIs(spec.get("wait"), True)
        self.assertGreaterEqual(
            _parse_go_duration_seconds(str(spec["timeout"])),
            2400,
            "platform-operators timeout must be at least 40m0s",
        )
        self.assertTrue(
            {"sources", "infrastructure", "secrets", "cert-manager-configs"}.issubset(
                _depends_on(operators)
            ),
            "platform-operators missing required stage dependencies: "
            f"{sorted(_depends_on(operators))}",
        )
        substitute_from = spec.get("postBuild", {}).get("substituteFrom", [])
        self.assertIn({"kind": "ConfigMap", "name": "cluster-settings"}, substitute_from)
        self.assertIn({"kind": "Secret", "name": "cluster-secrets"}, substitute_from)
        self.assertIn(
            "platform-operators",
            _depends_on(stages["apps"]),
            "apps stage must depend on platform-operators",
        )

    def test_platform_operators_owns_crd_operator_helmreleases_without_crs(self) -> None:
        stages = _load_stages()
        operator_docs = render_kustomize(_stage_path(stages["platform-operators"]))
        app_docs = render_kustomize(_stage_path(stages["apps"]))

        operator_hrs = _helm_releases(operator_docs)
        self.assertEqual(set(operator_hrs), PLATFORM_OPERATOR_RELEASES)

        app_hrs = set(_helm_releases(app_docs))
        self.assertEqual(
            app_hrs & PLATFORM_OPERATOR_RELEASES,
            set(),
            "platform operator HelmReleases must not remain in apps: "
            f"{app_hrs & PLATFORM_OPERATOR_RELEASES}",
        )

        leaked_crs = [
            (doc.get("kind"), doc.get("metadata", {}).get("name"))
            for doc in operator_docs
            if doc.get("kind") in PLATFORM_OPERATOR_CR_KINDS
        ]
        self.assertEqual(
            leaked_crs,
            [],
            f"platform-operators stage must not contain operator CRs: {leaked_crs}",
        )

        self.assertIn(
            {"name": "longhorn", "namespace": "longhorn-system"},
            operator_hrs[("monitoring", "kube-prometheus-stack")]["spec"].get("dependsOn", []),
        )
        self.assertIn(
            {"name": "kube-prometheus-stack", "namespace": "monitoring"},
            operator_hrs[("database", "cnpg")]["spec"].get("dependsOn", []),
        )
        self.assertIn(
            {"name": "cnpg", "namespace": "database"},
            operator_hrs[("database", "plugin-barman-cloud")]["spec"].get("dependsOn", []),
        )

        for key, hr in operator_hrs.items():
            spec = hr["spec"]
            self.assertEqual(
                spec.get("driftDetection", {}).get("mode"),
                "enabled",
                f"{key}: driftDetection must remain enabled",
            )
            self.assertEqual(
                spec.get("install", {}).get("remediation", {}).get("retries"),
                3,
                f"{key}: install remediation retries must remain 3",
            )
            self.assertEqual(
                spec.get("upgrade", {}).get("remediation", {}).get("retries"),
                3,
                f"{key}: upgrade remediation retries must remain 3",
            )

    def test_longhorn_helmrelease_interval_is_10m(self) -> None:
        stages = _load_stages()
        operator_hrs = _helm_releases(render_kustomize(_stage_path(stages["platform-operators"])))
        longhorn = operator_hrs[("longhorn-system", "longhorn")]
        self.assertEqual(longhorn["spec"].get("interval"), "10m")

    def test_prometheus_remote_write_middleware_in_platform_operators(self) -> None:
        stages = _load_stages()
        operator_docs = render_kustomize(_stage_path(stages["platform-operators"]))
        app_docs = render_kustomize(_stage_path(stages["apps"]))
        target = ("Middleware", "monitoring", "prometheus-remote-write-basic-auth")

        def _keys(docs: tuple[dict[str, Any], ...]) -> set[tuple[str, str, str]]:
            return {
                (
                    str(doc.get("kind")),
                    str(doc.get("metadata", {}).get("namespace", "")),
                    str(doc.get("metadata", {}).get("name", "")),
                )
                for doc in docs
            }

        self.assertIn(target, _keys(operator_docs))
        self.assertNotIn(target, _keys(app_docs))


if __name__ == "__main__":
    unittest.main()
