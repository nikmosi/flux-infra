#!/usr/bin/env python3
"""In-memory adapter tests for utils/migrate_pvc.py across the ClusterPort seam."""

from __future__ import annotations

import subprocess
import unittest
from typing import Any

import yaml

import migrate_pvc as mp


class InMemoryClusterAdapter:
    """In-memory ClusterPort adapter simulating PVCs, PVs, workloads, and migrator pods."""

    def __init__(
        self,
        namespace: str = "apps",
        *,
        dry_run: bool = False,
        migrator_phases: list[str] | None = None,
    ) -> None:
        self.namespace = namespace
        self.dry_run = dry_run
        self.pvcs: dict[str, dict[str, Any]] = {}
        self.pvs: dict[str, dict[str, Any]] = {}
        self.pods: dict[str, dict[str, Any]] = {}
        self.deployments: dict[str, dict[str, Any]] = {}
        self.statefulsets: dict[str, dict[str, Any]] = {}
        self.migrator_phases = list(migrator_phases or ["Succeeded"])
        self.events: list[str] = []
        self._pv_seq = 0

    def add_pvc(
        self,
        name: str,
        *,
        size: str = "10Gi",
        sc: str = "local-path",
        access_modes: list[str] | None = None,
    ) -> None:
        self._pv_seq += 1
        pv_name = f"pv-{name}-{self._pv_seq}"
        self.pvs[pv_name] = {
            "name": pv_name,
            "reclaimPolicy": "Delete",
            "claimRef": {"name": name, "namespace": self.namespace},
        }
        self.pvcs[name] = {
            "metadata": {"name": name, "namespace": self.namespace},
            "spec": {
                "resources": {"requests": {"storage": size}},
                "accessModes": access_modes or ["ReadWriteOnce"],
                "storageClassName": sc,
                "volumeName": pv_name,
            },
            "status": {"phase": "Bound"},
        }

    def kubectl(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.events.append("kubectl:" + " ".join(args))
        cmd = args[0]
        if cmd == "scale":
            wtype, name = args[1], args[2]
            replicas = int(next(a.split("=", 1)[1] for a in args if a.startswith("--replicas=")))
            store = self.deployments if wtype == "deployment" else self.statefulsets
            if name in store:
                store[name]["status"] = {"readyReplicas": replicas}
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")

        if cmd == "get" and "-o" in args and "jsonpath={.status.readyReplicas}" in args:
            wtype, name = args[1], args[2]
            store = self.deployments if wtype == "deployment" else self.statefulsets
            ready = store.get(name, {}).get("status", {}).get("readyReplicas", 0)
            return subprocess.CompletedProcess(["kubectl", *args], 0, str(ready), "")

        if cmd == "delete":
            kind, name = args[1], args[2]
            if kind == "pod":
                self.pods.pop(name, None)
            elif kind == "pvc":
                self.pvcs.pop(name, None)
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")

        if cmd == "patch" and args[1] == "pv":
            pv_name = args[2]
            pv = self.pvs[pv_name]
            joined = " ".join(args)
            if "Retain" in joined:
                pv["reclaimPolicy"] = "Retain"
            if "/spec/claimRef" in joined:
                pv.pop("claimRef", None)
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")

        if cmd == "logs":
            return subprocess.CompletedProcess(["kubectl", *args], 0, "DONE\n", "")

        raise AssertionError(f"Unexpected kubectl command: {args}")

    def kubectl_json(self, args: list[str]) -> dict[str, Any]:
        self.events.append("kubectl_json:" + " ".join(args))
        if args[:2] == ["get", "pvc"] and len(args) >= 3 and args[2] != "-n":
            return self.pvcs[args[2]]
        if args[:2] == ["get", "pvc"]:
            return {"items": list(self.pvcs.values())}
        if args[:2] == ["get", "deployment"] and len(args) >= 3 and args[2] != "-n":
            return self.deployments[args[2]]
        if args[:2] == ["get", "statefulset"] and len(args) >= 3 and args[2] != "-n":
            return self.statefulsets[args[2]]
        raise AssertionError(f"Unexpected kubectl_json command: {args}")

    def kubectl_jsonpath(self, args: list[str], jsonpath: str) -> str:
        self.events.append(f"kubectl_jsonpath:{' '.join(args)}:{jsonpath}")
        if args[:2] == ["get", "pvc"]:
            pvc = self.pvcs[args[2]]
            if jsonpath == "{.status.phase}":
                return str(pvc["status"]["phase"])
            if jsonpath == "{.spec.volumeName}":
                return str(pvc["spec"]["volumeName"])
            if jsonpath == "{.spec.storageClassName}":
                return str(pvc["spec"]["storageClassName"])
        if args[:2] == ["get", "pod"] and jsonpath == "{.status.phase}":
            if len(self.migrator_phases) > 1:
                return self.migrator_phases.pop(0)
            return self.migrator_phases[0]
        raise AssertionError(f"Unexpected kubectl_jsonpath: {args} {jsonpath}")

    def apply_manifest(self, manifest: str, *, title: str = "Apply") -> None:
        doc = yaml.safe_load(manifest)
        kind = doc["kind"]
        name = doc["metadata"]["name"]
        self.events.append(f"apply:{kind}:{name}")
        if kind == "PersistentVolumeClaim":
            spec = doc["spec"]
            # If an available retained PV exists, rebind to it (simulating Longhorn re-bind)
            retained = next(
                (
                    pv_name
                    for pv_name, pv in self.pvs.items()
                    if pv["reclaimPolicy"] == "Retain" and "claimRef" not in pv
                ),
                None,
            )
            if retained is not None:
                pv_name = retained
                self.pvs[pv_name]["claimRef"] = {"name": name, "namespace": self.namespace}
            else:
                self._pv_seq += 1
                pv_name = f"pv-{name}-{self._pv_seq}"
                self.pvs[pv_name] = {
                    "name": pv_name,
                    "reclaimPolicy": "Delete",
                    "claimRef": {"name": name, "namespace": self.namespace},
                }
            self.pvcs[name] = {
                "metadata": doc["metadata"],
                "spec": {**spec, "volumeName": pv_name},
                "status": {"phase": "Bound"},
            }
        elif kind == "Pod":
            self.pods[name] = doc
        else:
            raise AssertionError(f"Unexpected manifest kind: {kind}")

    def delete_manifest(self, manifest: str) -> None:
        doc = yaml.safe_load(manifest)
        self.events.append(f"delete_manifest:{doc['kind']}:{doc['metadata']['name']}")


class MigratePvcTests(unittest.TestCase):
    def test_validate_and_parse_size_gib(self) -> None:
        self.assertTrue(mp.validate_size("15Gi"))
        self.assertTrue(mp.validate_size("512Mi"))
        self.assertFalse(mp.validate_size("15G"))
        self.assertFalse(mp.validate_size("-5Gi"))
        self.assertEqual(mp.parse_size_gib("2Ti"), 2048.0)
        self.assertEqual(mp.parse_size_gib("512Mi"), 0.5)
        self.assertIsNone(mp.parse_size_gib("bad"))

    def test_full_nine_step_migration_sequence(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running", "Succeeded"])
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="20Gi", sc="local-path")
        original_pv = cluster.pvcs["demo-data"]["spec"]["volumeName"]

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )

        # Final PVC exists with original name, new size, new SC, bound to migrated PV
        final_pvc = cluster.pvcs["demo-data"]
        self.assertEqual(final_pvc["spec"]["resources"]["requests"]["storage"], "10Gi")
        self.assertEqual(final_pvc["spec"]["storageClassName"], "longhorn-low")
        migrated_pv = final_pvc["spec"]["volumeName"]
        self.assertNotEqual(migrated_pv, original_pv)
        self.assertEqual(cluster.pvs[migrated_pv]["reclaimPolicy"], "Retain")
        self.assertNotIn("demo-data-longhorn", cluster.pvcs)
        self.assertNotIn(mp.MIGRATOR_POD, cluster.pods)

        # Verify ordering: scale down -> temp PVC -> migrator -> delete temp PVC -> delete old PVC
        idx_scale = cluster.events.index("kubectl:scale deployment demo -n apps --replicas=0")
        idx_temp = cluster.events.index("apply:PersistentVolumeClaim:demo-data-longhorn")
        idx_pod = cluster.events.index(f"apply:Pod:{mp.MIGRATOR_POD}")
        idx_del_temp = cluster.events.index("kubectl:delete pvc demo-data-longhorn -n apps")
        idx_del_old = cluster.events.index("kubectl:delete pvc demo-data -n apps")
        idx_recreate = cluster.events.index("apply:PersistentVolumeClaim:demo-data")
        self.assertLess(idx_scale, idx_temp)
        self.assertLess(idx_temp, idx_pod)
        self.assertLess(idx_pod, idx_del_temp)
        self.assertLess(idx_del_temp, idx_del_old)
        self.assertLess(idx_del_old, idx_recreate)

    def test_migrator_failure_never_deletes_original_pvc(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Failed"])
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")

        with self.assertRaisesRegex(RuntimeError, "Migrator завершился с ошибкой"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

        self.assertIn("demo-data", cluster.pvcs)
        self.assertNotIn("kubectl:delete pvc demo-data -n apps", cluster.events)

    def test_same_storage_class_aborts_when_not_confirmed(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.add_pvc("demo-data", size="10Gi", sc="longhorn-low")

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            confirm_fn=lambda _prompt, _default: False,
            sleep_fn=lambda _: None,
        )

        self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))
        self.assertFalse(any(e.startswith("apply:") for e in cluster.events))

    def test_invalid_target_size_raises_before_any_mutation(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")

        with self.assertRaisesRegex(RuntimeError, "Некорректный размер PVC"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10GB",
                sleep_fn=lambda _: None,
            )

        self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))

    def test_list_pvc_for_deployment_and_statefulset(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["web"] = {
            "spec": {
                "template": {
                    "spec": {
                        "volumes": [
                            {"name": "cfg", "configMap": {"name": "web-cfg"}},
                            {"name": "data", "persistentVolumeClaim": {"claimName": "web-pvc"}},
                        ]
                    }
                }
            }
        }
        cluster.statefulsets["db"] = {
            "spec": {
                "replicas": 2,
                "volumeClaimTemplates": [{"metadata": {"name": "pgdata"}}],
            }
        }
        cluster.add_pvc("pgdata-db-0")

        self.assertEqual(mp.list_pvc_for_deployment(cluster, "web"), ["web-pvc"])
        self.assertEqual(mp.list_pvc_for_sts(cluster, "db"), ["pgdata-db-0"])


if __name__ == "__main__":
    unittest.main()
