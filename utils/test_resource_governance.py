#!/usr/bin/env python3
"""Tests for HelmRelease resource nesting and CloudNativePG governance."""

from __future__ import annotations

import unittest
from typing import Any

import yaml

from manifest_test_helpers import (
    APPS_DIR,
    CLUSTER_ROOT,
    OPERATORS_DIR,
    load_doc,
    render_kustomize,
)


class ResourceGovernanceTests(unittest.TestCase):
    def _assert_has_cpu_and_memory(self, resources: Any, context: str) -> None:
        self.assertIsInstance(resources, dict, f"{context}: resources must be a mapping")
        for section in ("requests", "limits"):
            block = resources.get(section)
            self.assertIsInstance(block, dict, f"{context}: missing resources.{section}")
            self.assertTrue(block.get("cpu"), f"{context}: missing resources.{section}.cpu")
            self.assertTrue(block.get("memory"), f"{context}: missing resources.{section}.memory")

    def test_alloy_resources_nested_under_alloy(self) -> None:
        doc = load_doc(APPS_DIR / "alloy.yaml", "HelmRelease", "alloy")
        values = doc["spec"]["values"]
        self.assertNotIn("resources", values, "Alloy ignores top-level spec.values.resources")
        self._assert_has_cpu_and_memory(values.get("alloy", {}).get("resources"), "alloy")

    def test_immich_resources_nested_under_containers_main(self) -> None:
        doc = load_doc(APPS_DIR / "immich.yaml", "HelmRelease", "immich")
        values = doc["spec"]["values"]
        for component in ("server", "valkey", "machine-learning"):
            comp = values[component]
            self.assertNotIn(
                "resources",
                comp,
                f"Immich {component} ignores direct {component}.resources",
            )
            resources = (
                comp.get("controllers", {})
                .get("main", {})
                .get("containers", {})
                .get("main", {})
                .get("resources")
            )
            self._assert_has_cpu_and_memory(resources, f"immich.{component}")

    def test_cnpg_clusters_have_resources_and_backup_retention(self) -> None:
        lab = load_doc(APPS_DIR / "cnpg.yaml", "Cluster", "lab-postgres")
        self._assert_has_cpu_and_memory(lab["spec"].get("resources"), "lab-postgres")
        self.assertNotIn("barmanObjectStore", lab["spec"].get("backup", {}))
        self.assertNotIn("retentionPolicy", lab["spec"].get("backup", {}))
        lab_store = load_doc(APPS_DIR / "cnpg.yaml", "ObjectStore", "lab-postgres-store")
        self.assertEqual(lab_store["spec"].get("retentionPolicy"), "30d")

        immich = load_doc(APPS_DIR / "immich-postgres.yaml", "Cluster", "immich-postgres")
        self._assert_has_cpu_and_memory(immich["spec"].get("resources"), "immich-postgres")
        self.assertNotIn("barmanObjectStore", immich["spec"].get("backup", {}))
        self.assertNotIn("retentionPolicy", immich["spec"].get("backup", {}))
        immich_store = load_doc(
            APPS_DIR / "immich-postgres.yaml",
            "ObjectStore",
            "immich-postgres-store",
        )
        self.assertEqual(immich_store["spec"].get("retentionPolicy"), "30d")

    def test_immich_postgres_barman_matches_lab_postgres_and_documents_superuser(self) -> None:
        lab_store = load_doc(APPS_DIR / "cnpg.yaml", "ObjectStore", "lab-postgres-store")["spec"][
            "configuration"
        ]
        immich_store = load_doc(
            APPS_DIR / "immich-postgres.yaml",
            "ObjectStore",
            "immich-postgres-store",
        )["spec"]["configuration"]

        self.assertEqual(
            immich_store.get("s3Credentials", {}).get("region"),
            lab_store["s3Credentials"]["region"],
            "immich-postgres must declare s3Credentials.region matching lab-postgres",
        )
        self.assertEqual(
            immich_store.get("wal"),
            lab_store["wal"],
            "immich-postgres WAL compression/parallelism must match lab-postgres",
        )
        self.assertEqual(
            immich_store.get("data"),
            lab_store["data"],
            "immich-postgres data backup compression/jobs must match lab-postgres",
        )

        role = load_doc(
            APPS_DIR / "immich-postgres.yaml",
            "DatabaseRole",
            "immich-postgres-role-immich",
        )
        if role.get("spec", {}).get("superuser"):
            text = (APPS_DIR / "immich-postgres.yaml").read_text(encoding="utf-8")
            self.assertIn(
                "superuser",
                "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#")),
                "immich-postgres superuser: true must be documented with a comment explaining why",
            )

    def test_cnpg_clusters_use_barman_plugin_and_explicit_podmonitors(self) -> None:
        cases = (
            (
                APPS_DIR / "cnpg.yaml",
                "lab-postgres",
                "lab-postgres-store",
                "lab-postgres-backup",
                "lab-postgres-metrics",
            ),
            (
                APPS_DIR / "immich-postgres.yaml",
                "immich-postgres",
                "immich-postgres-store",
                "immich-postgres-backup",
                "immich-postgres-metrics",
            ),
        )
        for path, cluster_name, store_name, backup_name, monitor_name in cases:
            self.assertNotEqual(monitor_name, cluster_name)
            cluster = load_doc(path, "Cluster", cluster_name)
            self.assertIs(cluster["spec"].get("monitoring", {}).get("enablePodMonitor"), False)

            plugins = cluster["spec"].get("plugins", [])
            self.assertIn(
                {
                    "name": "barman-cloud.cloudnative-pg.io",
                    "isWALArchiver": True,
                    "parameters": {"barmanObjectName": store_name},
                },
                plugins,
            )

            backup = load_doc(path, "ScheduledBackup", backup_name)
            self.assertEqual(backup["spec"].get("method"), "plugin")
            self.assertEqual(
                backup["spec"].get("pluginConfiguration"),
                {"name": "barman-cloud.cloudnative-pg.io"},
            )

            monitor = load_doc(path, "PodMonitor", monitor_name)
            self.assertEqual(monitor["metadata"].get("namespace"), "database")
            self.assertEqual(
                monitor["spec"].get("selector", {}).get("matchLabels"),
                {
                    "cnpg.io/cluster": cluster_name,
                    "cnpg.io/podRole": "instance",
                },
            )
            self.assertIn(
                {"port": "metrics"},
                monitor["spec"].get("podMetricsEndpoints", []),
            )

    def test_immich_postgres_initdb_uses_immich_db_user_secret(self) -> None:
        cluster = load_doc(APPS_DIR / "immich-postgres.yaml", "Cluster", "immich-postgres")
        role = load_doc(
            APPS_DIR / "immich-postgres.yaml",
            "DatabaseRole",
            "immich-postgres-role-immich",
        )
        initdb_secret = (
            cluster["spec"]
            .get("bootstrap", {})
            .get("initdb", {})
            .get("secret", {})
            .get("name")
        )
        role_secret = role["spec"]["passwordSecret"]["name"]
        self.assertEqual(initdb_secret, role_secret)
        self.assertEqual(initdb_secret, "immich-db-user")

    def test_flux_operator_has_resources_and_remediation(self) -> None:
        docs = render_kustomize(CLUSTER_ROOT / "infrastructure")
        hr = next(
            doc
            for doc in docs
            if doc.get("kind") == "HelmRelease"
            and (doc.get("metadata") or {}).get("name") == "flux-operator"
        )
        spec = hr["spec"]
        self._assert_has_cpu_and_memory(spec.get("values", {}).get("resources"), "flux-operator")
        self.assertEqual(
            spec.get("install", {}).get("remediation", {}).get("retries"),
            3,
            "flux-operator must set install.remediation.retries: 3",
        )
        self.assertEqual(
            spec.get("upgrade", {}).get("remediation", {}).get("retries"),
            3,
            "flux-operator must set upgrade.remediation.retries: 3",
        )

    def test_cnpg_operator_cpu_limit_above_100m(self) -> None:
        hr = load_doc(OPERATORS_DIR / "cnpg.yaml", "HelmRelease", "cnpg")
        resources = hr["spec"].get("values", {}).get("resources")
        self._assert_has_cpu_and_memory(resources, "cnpg-operator")
        cpu_limit = str(resources["limits"]["cpu"])
        if cpu_limit.endswith("m"):
            millicores = int(cpu_limit[:-1])
        else:
            millicores = int(float(cpu_limit) * 1000)
        self.assertGreater(
            millicores,
            100,
            f"cnpg operator limits.cpu ({cpu_limit}) must exceed 100m to avoid throttling",
        )

    def test_plugin_barman_cloud_declares_resources(self) -> None:
        hr = load_doc(
            OPERATORS_DIR / "plugin-barman-cloud.yaml",
            "HelmRelease",
            "plugin-barman-cloud",
        )
        self._assert_has_cpu_and_memory(
            hr["spec"].get("values", {}).get("resources"),
            "plugin-barman-cloud",
        )

    def test_forgesync_declares_resources(self) -> None:
        hr = load_doc(APPS_DIR / "forgesync.yaml", "HelmRelease", "forgesync")
        values = hr["spec"]["values"]
        self._assert_has_cpu_and_memory(values.get("resources"), "forgesync")

    def test_plane_resources_and_depends_on(self) -> None:
        doc = load_doc(APPS_DIR / "plane.yaml", "HelmRelease", "plane")
        spec = doc["spec"]

        depends_on = spec.get("dependsOn")
        self.assertIsInstance(depends_on, list, "plane must declare spec.dependsOn")
        self.assertIn({"name": "cnpg", "namespace": "database"}, depends_on)

        values = spec["values"]
        for component in ("api", "worker", "beatworker", "web", "space", "admin", "live"):
            comp = values.get(component)
            self.assertIsInstance(comp, dict, f"plane.{component}: missing component config")
            self.assertNotIn(
                "resources",
                comp,
                f"plane.{component}: plane-ce uses flat cpu/memory keys, not nested resources",
            )
            for key in ("cpuRequest", "memoryRequest", "cpuLimit", "memoryLimit"):
                self.assertTrue(comp.get(key), f"plane.{component}: missing {key}")

        patches = [
            patch
            for renderer in spec.get("postRenderers", [])
            for patch in renderer.get("kustomize", {}).get("patches", [])
        ]
        redis_patches = [
            patch
            for patch in patches
            if patch.get("target", {}).get("kind") == "StatefulSet"
            and patch.get("target", {}).get("name") == "plane-redis-wl"
        ]
        self.assertEqual(len(redis_patches), 1, "plane must patch resources onto plane-redis-wl")
        ops = yaml.safe_load(redis_patches[0]["patch"])
        resource_ops = [
            op for op in ops if op.get("path") == "/spec/template/spec/containers/0/resources"
        ]
        self.assertEqual(len(resource_ops), 1, "plane-redis-wl patch must set container resources")
        self._assert_has_cpu_and_memory(resource_ops[0].get("value"), "plane.redis")


if __name__ == "__main__":
    unittest.main()
