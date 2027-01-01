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


def _load_apps_docs() -> list[tuple[Path, dict[str, Any]]]:
    results: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(APPS_DIR.rglob("*.yaml")):
        if path.name.endswith(".enc.yaml") or "patches" in path.parts or "templates" in path.parts:
            continue
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if isinstance(doc, dict) and "kind" in doc:
                results.append((path, doc))
    return results


class StorageProtectionTests(unittest.TestCase):
    def _assert_prune_disabled(
        self,
        docs: list[tuple[Path, dict[str, Any]]],
        label: str,
    ) -> None:
        missing: list[str] = []
        for path, doc in docs:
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
            f"{label} missing {PRUNE_ANNOTATION}: disabled: {missing}",
        )

    def test_all_standalone_pvcs_disable_flux_pruning(self) -> None:
        pvcs = [
            (path, doc)
            for path, doc in _load_apps_docs()
            if doc.get("kind") == "PersistentVolumeClaim"
        ]
        self.assertGreater(len(pvcs), 0, "expected standalone PersistentVolumeClaims in apps/")
        self._assert_prune_disabled(pvcs, "standalone PVCs")

    def test_all_stateful_clusters_disable_flux_pruning(self) -> None:
        stateful_kinds = {"Cluster", "RabbitmqCluster"}
        clusters = [
            (path, doc)
            for path, doc in _load_apps_docs()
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
        self._assert_prune_disabled(clusters, "stateful clusters")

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

    def test_longhorn_declares_scheduled_s3_backup_recurring_job(self) -> None:
        longhorn_docs = [
            doc
            for path, doc in _load_apps_docs()
            if path == APPS_DIR / "longhorn.yaml"
        ]
        backup_targets = [
            doc
            for doc in longhorn_docs
            if doc.get("kind") == "BackupTarget"
            and (doc.get("metadata") or {}).get("name") == "default"
        ]
        self.assertEqual(
            len(backup_targets),
            1,
            "expected default Longhorn BackupTarget in "
            "clusters/my-cluster/releases/apps/longhorn.yaml",
        )
        target_spec: dict[str, Any] = backup_targets[0].get("spec") or {}
        self.assertTrue(
            str(target_spec.get("backupTargetURL", "")).startswith("s3://"),
            f"default BackupTarget must target s3://, got {target_spec.get('backupTargetURL')!r}",
        )
        self.assertTrue(
            target_spec.get("credentialSecret"),
            "default BackupTarget must specify credentialSecret",
        )

        backup_jobs = [
            doc
            for _, doc in _load_apps_docs()
            if doc.get("kind") == "RecurringJob"
            and (doc.get("spec") or {}).get("task") == "backup"
        ]
        self.assertGreaterEqual(
            len(backup_jobs),
            1,
            "Public GitOps Contour must declare at least one "
            "Longhorn RecurringJob with task: backup",
        )

        default_group_backup_jobs = [
            doc
            for doc in backup_jobs
            if "default" in ((doc.get("spec") or {}).get("groups") or [])
        ]
        self.assertGreaterEqual(
            len(default_group_backup_jobs),
            1,
            "at least one Longhorn backup RecurringJob must target the 'default' volume group",
        )

        for job in default_group_backup_jobs:
            meta = job.get("metadata") or {}
            spec = job.get("spec") or {}
            self.assertEqual(
                meta.get("namespace"),
                "longhorn-system",
                f"RecurringJob {meta.get('name')!r} must live in longhorn-system",
            )
            self.assertTrue(
                isinstance(spec.get("cron"), str) and bool(spec["cron"].strip()),
                f"RecurringJob {meta.get('name')!r} must define a non-empty cron schedule",
            )
            self.assertGreaterEqual(
                int(spec.get("retain", 0)),
                1,
                f"RecurringJob {meta.get('name')!r} must specify explicit retention >= 1",
            )
            self.assertGreaterEqual(
                int(spec.get("concurrency", 0)),
                1,
                f"RecurringJob {meta.get('name')!r} must specify concurrency >= 1",
            )

    def test_longhorn_alerts_catch_volumes_never_backed_up(self) -> None:
        prom_rule = load_doc(
            APPS_DIR / "longhorn-alerts.yaml",
            "PrometheusRule",
            "longhorn-alert-rules",
        )
        rules: list[dict[str, Any]] = [
            rule
            for group in (prom_rule.get("spec") or {}).get("groups") or []
            for rule in group.get("rules") or []
            if isinstance(rule, dict) and "alert" in rule
        ]
        by_name = {str(rule["alert"]): rule for rule in rules}
        self.assertIn("LonghornBackupStale", by_name)

        never_backed_up_rules = [
            rule
            for rule in rules
            if 'longhorn_volume_last_backup_at{pvc!=""}' in str(rule.get("expr", ""))
            and "== 0" in str(rule.get("expr", ""))
        ]
        self.assertGreaterEqual(
            len(never_backed_up_rules),
            1,
            "longhorn-alert-rules must alert on PVC-backed volumes with "
            "longhorn_volume_last_backup_at == 0 (never backed up)",
        )
        for rule in never_backed_up_rules:
            self.assertTrue(
                isinstance(rule.get("for"), str) and bool(rule["for"].strip()),
                f"alert {rule['alert']!r} must specify a 'for' grace period",
            )
            labels = rule.get("labels") or {}
            self.assertIn(
                labels.get("severity"),
                {"warning", "critical"},
                f"alert {rule['alert']!r} must set severity warning or critical",
            )


if __name__ == "__main__":
    unittest.main()
