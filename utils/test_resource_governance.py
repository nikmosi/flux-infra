#!/usr/bin/env python3
"""Tests for HelmRelease resource nesting and CloudNativePG governance."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
APPS_DIR = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps"


def _load_doc(path: Path, kind: str, name: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        meta = doc.get("metadata")
        if doc.get("kind") == kind and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in {path}")


class ResourceGovernanceTests(unittest.TestCase):
    def _assert_has_cpu_and_memory(self, resources: Any, context: str) -> None:
        self.assertIsInstance(resources, dict, f"{context}: resources must be a mapping")
        for section in ("requests", "limits"):
            block = resources.get(section)
            self.assertIsInstance(block, dict, f"{context}: missing resources.{section}")
            self.assertTrue(block.get("cpu"), f"{context}: missing resources.{section}.cpu")
            self.assertTrue(block.get("memory"), f"{context}: missing resources.{section}.memory")

    def test_alloy_resources_nested_under_alloy(self) -> None:
        doc = _load_doc(APPS_DIR / "alloy.yaml", "HelmRelease", "alloy")
        values = doc["spec"]["values"]
        self.assertNotIn("resources", values, "Alloy ignores top-level spec.values.resources")
        self._assert_has_cpu_and_memory(values.get("alloy", {}).get("resources"), "alloy")

    def test_immich_resources_nested_under_containers_main(self) -> None:
        doc = _load_doc(APPS_DIR / "immich.yaml", "HelmRelease", "immich")
        values = doc["spec"]["values"]
        for component in ("server", "machine-learning"):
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
        lab = _load_doc(APPS_DIR / "cnpg.yaml", "Cluster", "lab-postgres")
        self._assert_has_cpu_and_memory(lab["spec"].get("resources"), "lab-postgres")
        self.assertEqual(lab["spec"].get("backup", {}).get("retentionPolicy"), "30d")

        immich = _load_doc(APPS_DIR / "immich-postgres.yaml", "Cluster", "immich-postgres")
        self._assert_has_cpu_and_memory(immich["spec"].get("resources"), "immich-postgres")
        self.assertEqual(immich["spec"].get("backup", {}).get("retentionPolicy"), "30d")

    def test_plane_resources_and_depends_on(self) -> None:
        doc = _load_doc(APPS_DIR / "plane.yaml", "HelmRelease", "plane")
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
