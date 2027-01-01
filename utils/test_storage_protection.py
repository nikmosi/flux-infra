#!/usr/bin/env python3
"""Contract tests for Flux prune protection and single-disk resilience of stateful storage."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_test_helpers import load_doc

REPO_ROOT = Path(__file__).resolve().parent.parent
CLUSTER_ROOT = REPO_ROOT / "clusters" / "my-cluster"
APPS_DIR = CLUSTER_ROOT / "releases" / "apps"
PRUNE_ANNOTATION = "kustomize.toolkit.fluxcd.io/prune"


def _iter_apps_docs() -> list[tuple[Path, dict[str, Any]]]:
    results: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(APPS_DIR.rglob("*.yaml")):
        if path.name.endswith(".enc.yaml") or "patches" in path.parts or "templates" in path.parts:
            continue
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if isinstance(doc, dict) and "kind" in doc:
                results.append((path, doc))
    return results


class StorageProtectionTests(unittest.TestCase):
    def test_all_standalone_pvcs_disable_flux_pruning(self) -> None:
        pvcs = [
            (path, doc)
            for path, doc in _iter_apps_docs()
            if doc.get("kind") == "PersistentVolumeClaim"
        ]
        self.assertGreater(len(pvcs), 0, "expected standalone PersistentVolumeClaims in apps/")

        missing: list[str] = []
        for path, doc in pvcs:
            meta = doc.get("metadata") or {}
            annotations = meta.get("annotations") or {}
            if annotations.get(PRUNE_ANNOTATION) != "disabled":
                rel = path.relative_to(REPO_ROOT)
                missing.append(f"{rel}:{meta.get('namespace', 'default')}/{meta.get('name')}")

        self.assertEqual(
            missing,
            [],
            f"standalone PVCs missing {PRUNE_ANNOTATION}: disabled: {missing}",
        )

    def test_all_stateful_clusters_disable_flux_pruning(self) -> None:
        stateful_kinds = {"Cluster", "RabbitmqCluster"}
        clusters = [
            (path, doc)
            for path, doc in _iter_apps_docs()
            if doc.get("kind") in stateful_kinds
        ]
        found_names = {
            (doc.get("kind"), (doc.get("metadata") or {}).get("name"))
            for _, doc in clusters
        }
        self.assertTrue(
            {
                ("Cluster", "lab-postgres"),
                ("Cluster", "immich-postgres"),
                ("RabbitmqCluster", "lab-rabbitmq"),
            }.issubset(found_names),
            f"expected stateful clusters not all found; got {sorted(found_names)}",
        )

        missing: list[str] = []
        for path, doc in clusters:
            meta = doc.get("metadata") or {}
            annotations = meta.get("annotations") or {}
            if annotations.get(PRUNE_ANNOTATION) != "disabled":
                rel = path.relative_to(REPO_ROOT)
                missing.append(
                    f"{rel}:{doc.get('kind')}/{meta.get('namespace', 'default')}/{meta.get('name')}"
                )

        self.assertEqual(
            missing,
            [],
            f"stateful clusters missing {PRUNE_ANNOTATION}: disabled: {missing}",
        )

    def test_immich_postgres_survives_single_disk_failure(self) -> None:
        cluster = load_doc(APPS_DIR / "immich-postgres.yaml", "Cluster", "immich-postgres")
        spec: dict[str, Any] = cluster["spec"]
        instances = int(spec.get("instances", 1))
        storage_class = (spec.get("storage") or {}).get("storageClass")
        wal_storage_class = (spec.get("walStorage") or {}).get("storageClass")

        longhorn_hr = load_doc(
            CLUSTER_ROOT / "releases" / "operators" / "longhorn.yaml",
            "HelmRelease",
            "longhorn",
        )
        longhorn_replicas = int(
            longhorn_hr["spec"]["values"]["persistence"]["defaultClassReplicaCount"]
        )
        self.assertGreaterEqual(
            longhorn_replicas,
            3,
            "longhorn StorageClass must maintain at least 3 replicas",
        )

        has_multi_replica_storage = (
            storage_class == "longhorn" and wal_storage_class == "longhorn"
        )
        has_multi_instance_pg = instances >= 2 and (
            (spec.get("affinity") or {}).get("enablePodAntiAffinity", True) is True
        )
        self.assertTrue(
            has_multi_replica_storage or has_multi_instance_pg,
            "immich-postgres must survive a single-node disk failure "
            "(3-replica longhorn storageClass for both data and WAL, or >=2 Postgres instances); "
            f"got instances={instances}, storage={storage_class!r}, "
            f"walStorage={wal_storage_class!r}",
        )


if __name__ == "__main__":
    unittest.main()
