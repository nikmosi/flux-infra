#!/usr/bin/env python3
"""In-memory adapter tests for utils/migrate_pvc.py across the ClusterPort seam."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml
from rich.console import Console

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
        self.applied_manifests: dict[str, dict[str, Any]] = {}
        self.force_temp_pv_name: str | None = None
        self.force_rebind_pv_name: str | None = None
        self.pod_polls: list[list[str]] = []
        self.get_pods_returncode: int = 0
        self.get_pods_stderr: str = ""
        self.get_pvc_returncode: int = 0
        self.get_pvc_stderr: str = ""
        self.logs_timeouts_remaining: int = 0
        self.logs_call_timeouts: list[int | float | None] = []
        self.jsonpath_call_timeouts: list[int | float | None] = []
        self.pod_phase_timeout: bool = False
        self._pv_seq = 0

    def add_pvc(
        self,
        name: str,
        *,
        size: str = "10Gi",
        sc: str = "local-path",
        access_modes: list[str] | None = None,
        labels: dict[str, str] | None = None,
        annotations: dict[str, str] | None = None,
    ) -> None:
        self._pv_seq += 1
        pv_name = f"pv-{name}-{self._pv_seq}"
        self.pvs[pv_name] = {
            "name": pv_name,
            "reclaimPolicy": "Delete",
            "claimRef": {"name": name, "namespace": self.namespace},
        }
        metadata: dict[str, Any] = {"name": name, "namespace": self.namespace}
        if labels is not None:
            metadata["labels"] = dict(labels)
        if annotations is not None:
            metadata["annotations"] = dict(annotations)
        self.pvcs[name] = {
            "metadata": metadata,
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
        if self.dry_run:
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")
        cmd = args[0]
        if cmd == "cluster-info":
            return subprocess.CompletedProcess(
                ["kubectl", *args], 0, "Kubernetes control plane is running\n", ""
            )
        if cmd == "scale":
            wtype, name = args[1], args[2]
            replicas = int(next(a.split("=", 1)[1] for a in args if a.startswith("--replicas=")))
            store = self.deployments if wtype == "deployment" else self.statefulsets
            if name in store:
                store[name]["status"] = {"readyReplicas": replicas}
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")

        if cmd == "get" and args[1] == "pods":
            if self.get_pods_returncode != 0:
                return subprocess.CompletedProcess(
                    ["kubectl", *args], self.get_pods_returncode, "", self.get_pods_stderr
                )
            if self.pod_polls:
                pods = self.pod_polls.pop(0) if len(self.pod_polls) > 1 else self.pod_polls[0]
            else:
                pods = []
            stdout = "\n".join(f"pod/{p}" for p in pods)
            return subprocess.CompletedProcess(["kubectl", *args], 0, stdout, "")

        if cmd == "get" and args[1] == "pvc" and len(args) >= 3:
            if self.get_pvc_returncode != 0:
                return subprocess.CompletedProcess(
                    ["kubectl", *args], self.get_pvc_returncode, "", self.get_pvc_stderr
                )
            pvc_name = args[2]
            if pvc_name in self.pvcs:
                return subprocess.CompletedProcess(["kubectl", *args], 0, pvc_name, "")
            return subprocess.CompletedProcess(
                ["kubectl", *args],
                1,
                "",
                f'Error from server (NotFound): persistentvolumeclaims "{pvc_name}" not found',
            )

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
            patch_arg = next((a[3:] for a in args if a.startswith("-p=")), None)
            if patch_arg is not None:
                ops = json.loads(patch_arg)
                for op in ops:
                    if op.get("path") == "/spec/claimRef":
                        if op.get("op") == "remove":
                            pv.pop("claimRef", None)
                        elif op.get("op") in ("add", "replace"):
                            pv["claimRef"] = dict(op["value"])
            elif "/spec/claimRef" in joined:
                pv.pop("claimRef", None)
            return subprocess.CompletedProcess(["kubectl", *args], 0, "", "")

        if cmd == "logs":
            self.logs_call_timeouts.append(kw.get("timeout"))
            if self.logs_timeouts_remaining > 0:
                self.logs_timeouts_remaining -= 1
                raise subprocess.TimeoutExpired(["kubectl", *args], kw.get("timeout", 600))
            return subprocess.CompletedProcess(["kubectl", *args], 0, "DONE\n", "")

        raise AssertionError(f"Unexpected kubectl command: {args}")

    def kubectl_json(self, args: list[str]) -> dict[str, Any]:
        self.events.append("kubectl_json:" + " ".join(args))
        if args[:2] == ["get", "pvc"] and len(args) >= 3 and args[2] != "-n":
            return self.pvcs[args[2]]
        if args[:2] == ["get", "pvc"]:
            return {"items": list(self.pvcs.values())}
        if args[:2] == ["get", "deployment"] and len(args) >= 3 and args[2] != "-n":
            data = self.deployments[args[2]]
            if "spec" not in data:
                return {**data, "spec": {"selector": {"matchLabels": {"app": args[2]}}}}
            return data
        if args[:2] == ["get", "statefulset"] and len(args) >= 3 and args[2] != "-n":
            data = self.statefulsets[args[2]]
            if "spec" not in data:
                return {**data, "spec": {"selector": {"matchLabels": {"app": args[2]}}}}
            return data
        raise AssertionError(f"Unexpected kubectl_json command: {args}")

    def kubectl_jsonpath(
        self, args: list[str], jsonpath: str, *, timeout: float | None = None
    ) -> str:
        self.events.append(f"kubectl_jsonpath:{' '.join(args)}:{jsonpath}")
        if self.dry_run:
            return ""
        if args[:2] == ["get", "pvc"]:
            pvc = self.pvcs[args[2]]
            if jsonpath == "{.status.phase}":
                return str(pvc["status"]["phase"])
            if jsonpath == "{.spec.volumeName}":
                return str(pvc["spec"]["volumeName"])
            if jsonpath == "{.spec.storageClassName}":
                return str(pvc["spec"]["storageClassName"])
        if args[:2] == ["get", "pod"] and jsonpath == "{.status.phase}":
            self.jsonpath_call_timeouts.append(timeout)
            if self.pod_phase_timeout:
                raise subprocess.TimeoutExpired(["kubectl", *args], timeout or 0)
            pod_name = args[-1]
            stale_phase = (self.pods.get(pod_name) or {}).get("status", {}).get("phase")
            if stale_phase is not None:
                return str(stale_phase)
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
            self.applied_manifests[name] = doc
            if self.dry_run:
                return
            spec = doc["spec"]
            if self.force_temp_pv_name is not None and name.endswith("-longhorn"):
                pv_name = self.force_temp_pv_name
            elif self.force_rebind_pv_name is not None and not name.endswith("-longhorn"):
                pv_name = self.force_rebind_pv_name
            elif "volumeName" in spec:
                pv_name = spec["volumeName"]
                pv = self.pvs[pv_name]
                claim_ref = pv.get("claimRef")
                if claim_ref is not None and claim_ref != {
                    "namespace": self.namespace,
                    "name": name,
                }:
                    raise RuntimeError(f"PV {pv_name} claimRef mismatch: {claim_ref}")
            else:
                # Simulate matching pre-bound PV for (namespace, name), else dynamically provision
                matched = next(
                    (
                        cand_name
                        for cand_name, pv in self.pvs.items()
                        if pv["reclaimPolicy"] == "Retain"
                        and pv.get("claimRef") == {"namespace": self.namespace, "name": name}
                    ),
                    None,
                )
                if matched is not None:
                    pv_name = matched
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
            if name in self.pods:
                existing = self.pods[name]
                if existing.get("spec") != doc.get("spec"):
                    raise RuntimeError(f'Pod "{name}" is invalid: spec is immutable')
                return
            self.applied_manifests[name] = doc
            self.pods[name] = doc
        else:
            raise AssertionError(f"Unexpected manifest kind: {kind}")


class MigratePvcTests(unittest.TestCase):
    def _run_main(
        self,
        argv: list[str],
        cluster: InMemoryClusterAdapter | None = None,
        *,
        forbid_prompts: bool = False,
    ) -> tuple[int, str]:
        buf = io.StringIO()
        test_console = Console(file=buf, force_terminal=False, width=200)
        runner_patch = (
            patch.object(
                mp,
                "Runner",
                side_effect=AssertionError("Runner must not be instantiated"),
            )
            if cluster is None
            else patch.object(mp, "Runner", return_value=cluster)
        )
        with (
            patch.object(mp, "console", test_console),
            patch.object(mp, "_AUTO_CONFIRM", False),
            patch.object(mp.sys, "argv", argv),
            runner_patch,
            patch.object(mp.time, "sleep", lambda _: None),
        ):
            if forbid_prompts:
                with (
                    patch.object(
                        mp.Prompt,
                        "ask",
                        side_effect=AssertionError("Prompt.ask must not be called in --yes mode"),
                    ),
                    patch.object(
                        mp.Confirm,
                        "ask",
                        side_effect=AssertionError("Confirm.ask must not be called in --yes mode"),
                    ),
                ):
                    rc = mp.main()
            else:
                rc = mp.main()
        return rc, buf.getvalue()

    def test_validate_and_parse_size_gib(self) -> None:
        self.assertTrue(mp.validate_size("15Gi"))
        self.assertTrue(mp.validate_size("512Mi"))
        self.assertFalse(mp.validate_size("15G"))
        self.assertFalse(mp.validate_size("-5Gi"))
        self.assertEqual(mp.parse_size_gib("2Ti"), 2048.0)
        self.assertEqual(mp.parse_size_gib("512Mi"), 0.5)
        self.assertIsNone(mp.parse_size_gib("bad"))

    def test_parse_size_gib_supports_decimal_and_fractional_quantities(self) -> None:
        gib = 1024.0 ** 3
        self.assertAlmostEqual(mp.parse_size_gib("10G") or 0.0, 10e9 / gib)
        self.assertAlmostEqual(mp.parse_size_gib("500M") or 0.0, 500e6 / gib)
        self.assertAlmostEqual(mp.parse_size_gib("1000k") or 0.0, 1e6 / gib)
        self.assertAlmostEqual(mp.parse_size_gib("1T") or 0.0, 1e12 / gib)
        self.assertAlmostEqual(mp.parse_size_gib("1P") or 0.0, 1e15 / gib)
        self.assertAlmostEqual(mp.parse_size_gib("1E") or 0.0, 1e18 / gib)
        self.assertEqual(mp.parse_size_gib("1.5Gi"), 1.5)
        self.assertEqual(mp.parse_size_gib("0.5Ti"), 512.0)
        self.assertAlmostEqual(mp.parse_size_gib("2.5G") or 0.0, 2.5e9 / gib)
        self.assertEqual(mp.parse_size_gib("0Gi"), 0.0)
        for unparseable in ("1000K", "10gi", " 1Gi", "", "1073741824"):
            with self.subTest(unparseable=unparseable):
                self.assertIsNone(mp.parse_size_gib(unparseable))
        for rejected in ("1.5Gi", "10G", "500M", "10.0Gi"):
            with self.subTest(rejected=rejected):
                self.assertFalse(mp.validate_size(rejected))

    def test_main_shrink_warning_for_decimal_fractional_and_unparseable_source(self) -> None:
        cases = [
            ("10G", "9Gi", "Уменьшение PVC", True),
            ("1.5Gi", "1Gi", "Уменьшение PVC", True),
            ("10e9", "5Gi", "Не удалось сравнить размеры PVC", True),
            ("10G", "10Gi", "Уменьшение PVC", False),
        ]
        for source_size, target_size, expected_text, should_contain in cases:
            with self.subTest(source=source_size, target=target_size):
                cluster = InMemoryClusterAdapter("apps")
                cluster.deployments["demo"] = {
                    "spec": {"selector": {"matchLabels": {"app": "demo"}}},
                    "status": {"readyReplicas": 1},
                }
                cluster.add_pvc("demo-data", size=source_size, sc="local-path")
                argv = [
                    "migrate_pvc.py",
                    "--namespace",
                    "apps",
                    "--workload-type",
                    "deployment",
                    "--workload",
                    "demo",
                    "--pvc",
                    "demo-data",
                    "--target-size",
                    target_size,
                    "--yes",
                ]
                rc, output = self._run_main(argv, cluster)
                self.assertEqual(rc, 0)
                if should_contain:
                    self.assertIn(expected_text, output)
                else:
                    self.assertNotIn(expected_text, output)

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

    def test_list_pvc_handles_explicit_null_volumes_and_templates(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["stateless"] = {
            "spec": {"template": {"spec": {"volumes": None}}}
        }
        cluster.statefulsets["empty-sts"] = {
            "spec": {"replicas": 1, "volumeClaimTemplates": None}
        }
        self.assertEqual(mp.list_pvc_for_deployment(cluster, "stateless"), [])
        self.assertEqual(mp.list_pvc_for_sts(cluster, "empty-sts"), [])

    def test_build_pvc_manifest_uses_safe_yaml_serialization(self) -> None:
        # Special YAML characters must round-trip cleanly rather than injecting keys
        manifest = mp.build_pvc_manifest(
            "pvc: injected\n  bad",
            "ns: test",
            "10Gi",
            ["ReadWriteOnce"],
            "sc: special",
            volume_name="pv: 'quoted'",
        )
        parsed = yaml.safe_load(manifest)
        self.assertEqual(parsed["metadata"]["name"], "pvc: injected\n  bad")
        self.assertEqual(parsed["metadata"]["namespace"], "ns: test")
        self.assertEqual(parsed["spec"]["storageClassName"], "sc: special")
        self.assertEqual(parsed["spec"]["volumeName"], "pv: 'quoted'")
        self.assertEqual(parsed["spec"]["resources"]["requests"]["storage"], "10Gi")
        self.assertEqual(parsed["spec"]["accessModes"], ["ReadWriteOnce"])

        without_vol = yaml.safe_load(
            mp.build_pvc_manifest("data", "apps", "5Gi", ["ReadWriteOnce"], "longhorn-low")
        )
        self.assertNotIn("volumeName", without_vol["spec"])

    def test_empty_pv_name_aborts_before_deleting_either_pvc(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        cluster.force_temp_pv_name = ""

        with self.assertRaisesRegex(RuntimeError, "volumeName"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

        self.assertIn("demo-data-longhorn", cluster.pvcs)
        self.assertIn("demo-data", cluster.pvcs)
        self.assertNotIn("kubectl:delete pvc demo-data-longhorn -n apps", cluster.events)
        self.assertNotIn("kubectl:delete pvc demo-data -n apps", cluster.events)

    def test_claim_ref_targets_specific_pvc_and_volume_name_is_pinned(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )

        migrated_pv = cluster.pvcs["demo-data"]["spec"]["volumeName"]
        self.assertEqual(
            cluster.pvs[migrated_pv]["claimRef"],
            {"namespace": "apps", "name": "demo-data"},
        )
        # Ensure we replaced claimRef instead of removing it cluster-wide
        self.assertFalse(any('"op":"remove"' in e for e in cluster.events))
        self.assertFalse(any('"op": "remove"' in e for e in cluster.events))

        # Temp PVC must not pin volumeName; recreated PVC must pin it to migrated_pv
        self.assertNotIn("volumeName", cluster.applied_manifests["demo-data-longhorn"]["spec"])
        self.assertEqual(
            cluster.applied_manifests["demo-data"]["spec"]["volumeName"],
            migrated_pv,
        )

        # Final verification must read PVC spec once, not twice via jsonpath
        final_reads = [
            e
            for e in cluster.events
            if e.startswith("kubectl_json:get pvc demo-data -n apps")
            or (
                e.startswith("kubectl_jsonpath:get pvc demo-data -n apps")
                and not e.endswith(":{.status.phase}")
            )
        ]
        # One initial read + one final read = 2 total
        self.assertEqual(len(final_reads), 2)

    def test_mismatched_final_pv_raises_error(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        cluster.force_rebind_pv_name = "pv-stolen-by-other"

        with self.assertRaisesRegex(RuntimeError, "pv-stolen-by-other"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

    def test_wait_pods_gone_waits_for_actual_pods_not_ready_replicas(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {
            "spec": {"selector": {"matchLabels": {"app": "demo"}}},
            "status": {"readyReplicas": 0},
        }
        cluster.pod_polls = [["demo-terminating-abc"], []]
        sleeps: list[float] = []

        mp._wait_pods_gone(
            cluster, "apps", "demo", "deployment", timeout=10, sleep_fn=sleeps.append
        )

        self.assertEqual(len(sleeps), 1)
        pod_checks = [e for e in cluster.events if e.startswith("kubectl:get pods -n apps")]
        self.assertEqual(len(pod_checks), 2)
        self.assertTrue(all("-l app=demo" in e for e in pod_checks))

    def test_wait_pods_gone_raises_on_kubectl_error(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {
            "spec": {"selector": {"matchLabels": {"app": "demo"}}},
            "status": {"readyReplicas": 0},
        }
        cluster.get_pods_returncode = 1
        cluster.get_pods_stderr = "forbidden"

        with self.assertRaisesRegex(RuntimeError, "forbidden"):
            mp._wait_pods_gone(
                cluster, "apps", "demo", "deployment", timeout=10, sleep_fn=lambda _: None
            )

    def test_wait_pods_gone_raises_on_timeout_and_blocks_migration(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {
            "spec": {"selector": {"matchLabels": {"app": "demo"}}},
            "status": {"readyReplicas": 0},
        }
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        cluster.pod_polls = [["demo-stuck-0"]]
        sleeps: list[float] = []

        # Poll twice before exceeding timeout so the polling loop itself is exercised.
        with (
            patch("migrate_pvc.time.time", side_effect=[0.0, 1.0, 2.0, 121.0]),
            self.assertRaisesRegex(RuntimeError, "не остановились"),
        ):
            mp._wait_pods_gone(
                cluster, "apps", "demo", "deployment", timeout=120, sleep_fn=sleeps.append
            )
        self.assertEqual(len(sleeps), 2)

        cluster.get_pods_returncode = 1
        cluster.get_pods_stderr = "api unavailable"
        with self.assertRaisesRegex(RuntimeError, "api unavailable"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )
        self.assertNotIn("apply:PersistentVolumeClaim:demo-data-longhorn", cluster.events)

    def test_wait_pods_gone_raises_when_selector_missing(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"spec": {}, "status": {"readyReplicas": 0}}

        with self.assertRaisesRegex(RuntimeError, "selector"):
            mp._wait_pods_gone(
                cluster, "apps", "demo", "deployment", timeout=10, sleep_fn=lambda _: None
            )

    def test_migrator_pod_excludes_lost_and_found_and_preserves_dotfiles(self) -> None:
        manifest = mp.build_migrator_pod_manifest("apps", "src-pvc", "dst-pvc")
        pod = yaml.safe_load(manifest)
        cmd = pod["spec"]["containers"][0]["command"]
        self.assertEqual(cmd[:2], ["sh", "-c"])
        script: str = cmd[2]

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dst = Path(tmp) / "dst"
            src.mkdir()
            dst.mkdir()
            (src / "data.txt").write_text("hello")
            (src / ".hidden").write_text("secret-dot")
            (src / "..double").write_text("double-dot")
            (src / "-dashfile").write_text("dash")
            (src / "subdir").mkdir()
            (src / "subdir" / "nested.txt").write_text("nested")
            (src / "subdir" / "lost+found").mkdir()
            (src / "subdir" / "lost+found" / "keep.txt").write_text("keep-nested")
            (src / "lost+found").mkdir()
            (src / "lost+found" / "ignore.txt").write_text("ignore-root")
            os.symlink("/nonexistent-target", src / "dangling-link")

            adapted = script.replace("/source", str(src)).replace("/destination", str(dst))
            res = subprocess.run(["sh", "-c", adapted], check=True, capture_output=True, text=True)

            self.assertIn("DONE", res.stdout)
            self.assertFalse((dst / "lost+found").exists())
            self.assertEqual((dst / "data.txt").read_text(), "hello")
            self.assertEqual((dst / ".hidden").read_text(), "secret-dot")
            self.assertEqual((dst / "..double").read_text(), "double-dot")
            self.assertEqual((dst / "-dashfile").read_text(), "dash")
            self.assertEqual((dst / "subdir" / "nested.txt").read_text(), "nested")
            self.assertEqual(
                (dst / "subdir" / "lost+found" / "keep.txt").read_text(), "keep-nested"
            )
            self.assertTrue((dst / "dangling-link").is_symlink())
            self.assertEqual(os.readlink(dst / "dangling-link"), "/nonexistent-target")

    def test_migrator_pod_uses_workload_security_context_and_supports_root(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["grafana"] = {
            "spec": {
                "selector": {"matchLabels": {"app": "grafana"}},
                "template": {
                    "spec": {
                        "securityContext": {"runAsUser": 472, "fsGroup": 472},
                        "containers": [{"name": "grafana"}],
                    }
                },
            },
            "status": {"readyReplicas": 1},
        }
        cluster.add_pvc("grafana-data", size="10Gi", sc="local-path")

        mp.migrate_pvc(
            cluster,
            "grafana-data",
            "deployment",
            "grafana",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )

        sc = cluster.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]
        self.assertTrue(sc["runAsNonRoot"])
        self.assertEqual(sc["runAsUser"], 472)
        self.assertEqual(sc["runAsGroup"], 472)
        self.assertEqual(sc["fsGroup"], 472)

        # Explicit overrides win and root UID sets runAsNonRoot=False + minimal caps
        root_pod = yaml.safe_load(
            mp.build_migrator_pod_manifest(
                "apps", "src", "dst", run_as_user=0, run_as_group=0, fs_group=None
            )
        )
        root_sc = root_pod["spec"]["securityContext"]
        self.assertFalse(root_sc["runAsNonRoot"])
        self.assertEqual(root_sc["runAsUser"], 0)
        self.assertEqual(root_sc["runAsGroup"], 0)
        self.assertNotIn("fsGroup", root_sc)
        self.assertEqual(
            root_pod["spec"]["containers"][0]["securityContext"]["capabilities"],
            {"drop": ["ALL"], "add": ["CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER"]},
        )

        # StatefulSet volumeClaimTemplates + sidecar without securityContext before main container
        sts_cluster = InMemoryClusterAdapter("apps")
        sts_cluster.statefulsets["pg"] = {
            "spec": {
                "selector": {"matchLabels": {"app": "pg"}},
                "volumeClaimTemplates": [{"metadata": {"name": "data"}}],
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "sidecar",
                                "volumeMounts": [{"name": "data", "mountPath": "/ro"}],
                            },
                            {
                                "name": "postgres",
                                "securityContext": {"runAsUser": 999, "runAsGroup": 998},
                                "volumeMounts": [{"name": "data", "mountPath": "/var/lib/pg"}],
                            },
                        ]
                    }
                },
            },
            "status": {"readyReplicas": 1},
        }
        sts_cluster.add_pvc("data-pg-0", size="10Gi", sc="local-path")
        mp.migrate_pvc(
            sts_cluster,
            "data-pg-0",
            "statefulset",
            "pg",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )
        sts_sc = sts_cluster.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]
        self.assertEqual(sts_sc["runAsUser"], 999)
        self.assertEqual(sts_sc["runAsGroup"], 998)
        self.assertEqual(sts_sc["fsGroup"], 998)

        # Overriding run_as_user=0 omits fsGroup and cascades GID to 0
        sts_cluster2 = InMemoryClusterAdapter("apps")
        sts_cluster2.statefulsets["pg"] = sts_cluster.statefulsets["pg"]
        sts_cluster2.add_pvc("data-pg-0", size="10Gi", sc="local-path")
        mp.migrate_pvc(
            sts_cluster2,
            "data-pg-0",
            "statefulset",
            "pg",
            target_size="10Gi",
            target_sc="longhorn-low",
            run_as_user=0,
            sleep_fn=lambda _: None,
        )
        sts_sc2 = sts_cluster2.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]
        self.assertEqual(sts_sc2["runAsUser"], 0)
        self.assertEqual(sts_sc2["runAsGroup"], 0)
        self.assertNotIn("fsGroup", sts_sc2)

        # Explicit container-level securityContext fallback for the container mounting the PVC
        cluster2 = InMemoryClusterAdapter("apps")
        cluster2.deployments["upsnap"] = {
            "spec": {
                "selector": {"matchLabels": {"app": "upsnap"}},
                "template": {
                    "spec": {
                        "volumes": [
                            {"name": "data", "persistentVolumeClaim": {"claimName": "upsnap-data"}}
                        ],
                        "containers": [
                            {
                                "name": "upsnap",
                                "securityContext": {"runAsUser": 101, "runAsGroup": 102},
                                "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                            }
                        ],
                    }
                },
            },
            "status": {"readyReplicas": 1},
        }
        cluster2.add_pvc("upsnap-data", size="5Gi", sc="local-path")
        mp.migrate_pvc(
            cluster2,
            "upsnap-data",
            "deployment",
            "upsnap",
            target_size="5Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )
        sc2 = cluster2.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]
        self.assertTrue(sc2["runAsNonRoot"])
        self.assertEqual(sc2["runAsUser"], 101)
        self.assertEqual(sc2["runAsGroup"], 102)
        self.assertEqual(sc2["fsGroup"], 102)

    def test_inherited_root_uid_without_groups_omits_fs_group(self) -> None:
        for source, workload_spec in (
            (
                "pod",
                {
                    "selector": {"matchLabels": {"app": "root-pod"}},
                    "template": {
                        "spec": {
                            "securityContext": {"runAsUser": 0},
                            "containers": [{"name": "app"}],
                        }
                    },
                },
            ),
            (
                "container",
                {
                    "selector": {"matchLabels": {"app": "root-ctr"}},
                    "template": {
                        "spec": {
                            "volumes": [
                                {"name": "data", "persistentVolumeClaim": {"claimName": "root-pvc"}}
                            ],
                            "containers": [
                                {
                                    "name": "app",
                                    "securityContext": {"runAsUser": 0},
                                    "volumeMounts": [{"name": "data", "mountPath": "/data"}],
                                }
                            ],
                        }
                    },
                },
            ),
        ):
            with self.subTest(source=source):
                cluster = InMemoryClusterAdapter("apps")
                cluster.deployments["root-app"] = {
                    "spec": workload_spec,
                    "status": {"readyReplicas": 1},
                }
                cluster.add_pvc("root-pvc", size="5Gi", sc="local-path")
                mp.migrate_pvc(
                    cluster,
                    "root-pvc",
                    "deployment",
                    "root-app",
                    target_size="5Gi",
                    target_sc="longhorn-low",
                    sleep_fn=lambda _: None,
                )
                sc = cluster.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]
                self.assertFalse(sc["runAsNonRoot"])
                self.assertEqual(sc["runAsUser"], 0)
                self.assertEqual(sc["runAsGroup"], 0)
                self.assertNotIn("fsGroup", sc)

    def test_inherited_root_uid_preserves_explicit_fs_group_or_gid(self) -> None:
        wl_fs = {
            "spec": {
                "template": {
                    "spec": {
                        "securityContext": {"runAsUser": 0, "fsGroup": 2000},
                        "containers": [{"name": "app"}],
                    }
                }
            }
        }
        self.assertEqual(mp._extract_security_context(wl_fs, "pvc"), (0, 2000, 2000))

        wl_gid = {
            "spec": {
                "template": {
                    "spec": {
                        "securityContext": {"runAsUser": 0, "runAsGroup": 3000},
                        "containers": [{"name": "app"}],
                    }
                }
            }
        }
        self.assertEqual(mp._extract_security_context(wl_gid, "pvc"), (0, 3000, 3000))

        wl_gid_zero = {
            "spec": {
                "template": {
                    "spec": {
                        "securityContext": {"runAsUser": 0, "runAsGroup": 0},
                        "containers": [{"name": "app"}],
                    }
                }
            }
        }
        self.assertEqual(mp._extract_security_context(wl_gid_zero, "pvc"), (0, 0, 0))

    def test_list_pvc_for_sts_works_when_replicas_zero(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.statefulsets["db"] = {
            "spec": {
                "replicas": 0,
                "volumeClaimTemplates": [{"metadata": {"name": "pgdata"}}],
            }
        }
        cluster.add_pvc("pgdata-db-10")
        cluster.add_pvc("pgdata-db-0")
        cluster.add_pvc("pgdata-db-2")
        cluster.add_pvc("pgdata-db-backup-0")

        self.assertEqual(
            mp.list_pvc_for_sts(cluster, "db"),
            ["pgdata-db-0", "pgdata-db-2", "pgdata-db-10"],
        )

    def test_validate_size_rejects_zero_sizes(self) -> None:
        for bad in ("0Gi", "0Mi", "0Ki", "0Ti", "00Gi", "10Gi\n"):
            with self.subTest(size=bad):
                self.assertFalse(mp.validate_size(bad))
        cluster = InMemoryClusterAdapter("apps")
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        with self.assertRaisesRegex(RuntimeError, "Некорректный размер PVC"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="0Gi",
                sleep_fn=lambda _: None,
            )
        self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))

    def test_unused_helpers_removed(self) -> None:
        self.assertFalse(hasattr(mp, "print_panel"))
        self.assertFalse(hasattr(mp.SubprocessKubectlAdapter, "delete_manifest"))
        self.assertFalse(hasattr(mp.ClusterPort, "delete_manifest"))

    def test_source_pvc_data_avoids_duplicate_spec_read(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        source_pvc_data = cluster.pvcs["demo-data"]

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            source_pvc_data=source_pvc_data,
            sleep_fn=lambda _: None,
        )

        pvc_json_reads = [
            e for e in cluster.events if e.startswith("kubectl_json:get pvc demo-data -n apps")
        ]
        # Only the final verification read; initial source PVC spec was passed in.
        self.assertEqual(len(pvc_json_reads), 1)

    def test_build_label_selector_supports_match_expressions(self) -> None:
        wl = {
            "spec": {
                "selector": {
                    "matchLabels": {"app": "demo"},
                    "matchExpressions": [
                        {"key": "env", "operator": "In", "values": ["prod", "staging"]},
                        {"key": "tier", "operator": "NotIn", "values": ["canary"]},
                        {"key": "managed", "operator": "Exists"},
                        {"key": "legacy", "operator": "DoesNotExist"},
                    ],
                }
            }
        }
        self.assertEqual(
            mp._build_label_selector(wl, "deployment", "demo"),
            "app=demo,env in (prod,staging),tier notin (canary),managed,!legacy",
        )
        bad_wl = {
            "spec": {"selector": {"matchExpressions": [{"key": "x", "operator": "Unknown"}]}}
        }
        with self.assertRaisesRegex(RuntimeError, "Unknown"):
            mp._build_label_selector(bad_wl, "deployment", "demo")

    def test_pending_old_pvc_deleted_before_claim_ref_patch(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.pvcs["demo-data"] = {
            "metadata": {"name": "demo-data", "namespace": "apps"},
            "spec": {
                "resources": {"requests": {"storage": "10Gi"}},
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": "local-path",
            },
            "status": {"phase": "Pending"},
        }
        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )
        idx_del_old = cluster.events.index("kubectl:delete pvc demo-data -n apps")
        idx_claim_patch = next(
            i for i, e in enumerate(cluster.events) if "/spec/claimRef" in e
        )
        self.assertLess(idx_del_old, idx_claim_patch)

    def test_dry_run_migration_completes_with_placeholder_pv(self) -> None:
        cluster = InMemoryClusterAdapter("apps", dry_run=True)
        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )
        self.assertEqual(
            cluster.applied_manifests["demo-data"]["spec"]["volumeName"], "dry-run-pv"
        )

    def test_main_yes_defaults_target_size_to_source_size_without_prompting(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {
            "spec": {"selector": {"matchLabels": {"app": "demo"}}},
            "status": {"readyReplicas": 1},
        }
        cluster.add_pvc("demo-data", size="15Gi", sc="local-path")

        argv = [
            "migrate_pvc.py",
            "--namespace",
            "apps",
            "--workload-type",
            "deployment",
            "--workload",
            "demo",
            "--pvc",
            "demo-data",
            "--yes",
        ]
        with (
            patch.object(mp, "_AUTO_CONFIRM", False),
            patch.object(mp.sys, "argv", argv),
            patch.object(mp, "Runner", return_value=cluster),
            patch.object(mp.time, "sleep", lambda _: None),
            patch.object(
                mp.Prompt,
                "ask",
                side_effect=AssertionError("Prompt.ask must not be called in --yes mode"),
            ),
            patch.object(
                mp.Confirm,
                "ask",
                side_effect=AssertionError("Confirm.ask must not be called in --yes mode"),
            ),
        ):
            rc = mp.main()

        self.assertEqual(rc, 0)
        self.assertEqual(
            cluster.applied_manifests["demo-data-longhorn"]["spec"]["resources"]["requests"][
                "storage"
            ],
            "15Gi",
        )
        self.assertEqual(
            cluster.applied_manifests["demo-data"]["spec"]["resources"]["requests"]["storage"],
            "15Gi",
        )

    def test_main_yes_fails_non_interactively_when_required_flags_missing(self) -> None:
        cases = [
            (["--workload", "demo", "--pvc", "demo-data"], ["--workload-type"]),
            (["--workload-type", "deployment", "--pvc", "demo-data"], ["--workload"]),
            (
                ["--workload-type", "deployment", "--workload", "   ", "--pvc", "demo-data"],
                ["--workload"],
            ),
            (["--workload-type", "deployment", "--workload", "demo"], ["--pvc"]),
            ([], ["--workload-type", "--workload", "--pvc"]),
        ]
        for extra_args, expected_flags in cases:
            with self.subTest(missing=expected_flags, extra=extra_args):
                argv = ["migrate_pvc.py", "--namespace", "apps", "--yes", *extra_args]
                rc, output = self._run_main(argv, cluster=None, forbid_prompts=True)
                self.assertEqual(rc, 1)
                for flag in expected_flags:
                    self.assertIn(flag, output)

    def test_migrate_pvc_auto_confirm_defaults_target_size_without_prompting(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="15Gi", sc="local-path")

        with (
            patch.object(mp, "_AUTO_CONFIRM", True),
            patch.object(
                mp.Prompt,
                "ask",
                side_effect=AssertionError("Prompt.ask must not be called when _AUTO_CONFIRM=True"),
            ),
        ):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size=None,
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

        self.assertEqual(
            cluster.applied_manifests["demo-data"]["spec"]["resources"]["requests"]["storage"],
            "15Gi",
        )

    def test_log_and_log_cmd_handle_bracketed_strings_without_markup_error(self) -> None:
        buf = io.StringIO()
        test_console = Console(file=buf, force_terminal=False, width=200)
        with patch.object(mp, "console", test_console):
            mp.log_cmd(
                [
                    "kubectl",
                    "patch",
                    "pv",
                    "pv-1",
                    "--type=json",
                    '-p=[{"op":"add","path":"/spec/claimRef"}]',
                ]
            )
            mp.log_cmd(["kubectl", "annotate", "pvc/data", "note=[/foo]"])
            mp.log("INFO", "kubectl output with [/bar] and [baz]")

        output = buf.getvalue()
        self.assertIn('[{"op":"add","path":"/spec/claimRef"}]', output)
        self.assertIn("note=[/foo]", output)
        self.assertIn("kubectl output with [/bar] and [baz]", output)

    def test_apply_manifest_logs_bracketed_kubectl_stdout_without_markup_error(self) -> None:
        buf = io.StringIO()
        test_console = Console(file=buf, force_terminal=False, width=200)
        adapter = mp.SubprocessKubectlAdapter(dry_run=False, namespace="apps")
        fake_cp = subprocess.CompletedProcess(
            ["kubectl", "apply", "-f", "-"],
            0,
            "persistentvolumeclaim/demo configured [/spec/claimRef]\n",
            "",
        )
        with (
            patch.object(mp, "console", test_console),
            patch.object(mp.subprocess, "run", return_value=fake_cp),
        ):
            adapter.apply_manifest("apiVersion: v1\nkind: PersistentVolumeClaim\n")

        self.assertIn(
            "persistentvolumeclaim/demo configured [/spec/claimRef]",
            buf.getvalue(),
        )

    def test_retry_deletes_stale_succeeded_migrator_pod_before_applying_new_pod(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running", "Succeeded"])
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        stale_manifest = yaml.safe_load(
            mp.build_migrator_pod_manifest("apps", "demo-data", "demo-data-longhorn")
        )
        stale_manifest["status"] = {"phase": "Succeeded"}
        cluster.pods[mp.MIGRATOR_POD] = stale_manifest

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )

        idx_pre_delete = cluster.events.index(
            f"kubectl:delete pod {mp.MIGRATOR_POD} -n apps --ignore-not-found --wait=true"
        )
        idx_apply_pod = cluster.events.index(f"apply:Pod:{mp.MIGRATOR_POD}")
        self.assertLess(idx_pre_delete, idx_apply_pod)
        phase_checks = [
            e
            for e in cluster.events
            if e == f"kubectl_jsonpath:get pod -n apps {mp.MIGRATOR_POD}:{{.status.phase}}"
        ]
        self.assertEqual(len(phase_checks), 2)

    def test_retry_deletes_stale_failed_migrator_pod_before_applying_updated_spec(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Succeeded"])
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        stale_manifest = yaml.safe_load(
            mp.build_migrator_pod_manifest(
                "apps", "demo-data", "demo-data-longhorn", run_as_user=1000
            )
        )
        stale_manifest["status"] = {"phase": "Failed"}
        cluster.pods[mp.MIGRATOR_POD] = stale_manifest

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            run_as_user=0,
            sleep_fn=lambda _: None,
        )

        idx_pre_delete = cluster.events.index(
            f"kubectl:delete pod {mp.MIGRATOR_POD} -n apps --ignore-not-found --wait=true"
        )
        idx_apply_pod = cluster.events.index(f"apply:Pod:{mp.MIGRATOR_POD}")
        self.assertLess(idx_pre_delete, idx_apply_pod)
        self.assertEqual(
            cluster.applied_manifests[mp.MIGRATOR_POD]["spec"]["securityContext"]["runAsUser"], 0
        )

    def test_wait_for_migrator_retries_after_logs_timeout_until_succeeded(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running", "Succeeded"])
        cluster.logs_timeouts_remaining = 1
        sleeps: list[float] = []

        mp.wait_for_migrator(cluster, sleep_fn=sleeps.append)

        self.assertEqual(sleeps, [5])
        log_calls = [
            e for e in cluster.events if e == f"kubectl:logs -n apps {mp.MIGRATOR_POD} -f"
        ]
        phase_checks = [
            e
            for e in cluster.events
            if e == f"kubectl_jsonpath:get pod -n apps {mp.MIGRATOR_POD}:{{.status.phase}}"
        ]
        self.assertEqual(len(log_calls), 2)
        self.assertEqual(len(phase_checks), 2)

    def test_wait_for_migrator_raises_when_overall_timeout_exceeded(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running"])
        cluster.logs_timeouts_remaining = 2
        sleeps: list[float] = []

        with (
            patch(
                "migrate_pvc.time.time",
                side_effect=[
                    0.0,
                    100.0,
                    200.0,
                    300.0,
                    700.0,
                    800.0,
                    900.0,
                    float(mp.MIGRATOR_TIMEOUT_S + 1),
                ],
            ),
            self.assertRaisesRegex(
                RuntimeError, f"Migrator не завершился за {mp.MIGRATOR_TIMEOUT_S}с"
            ),
        ):
            mp.wait_for_migrator(cluster, sleep_fn=sleeps.append)

        self.assertEqual(sleeps, [5.0, 5.0])

    def test_wait_for_migrator_clamps_timeout_to_remaining_deadline(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running", "Running"])
        cluster.logs_timeouts_remaining = 2
        sleeps: list[float] = []

        # start=0 -> deadline=1800
        # iter 1: logs 1680 (120s left), status 1780 (20s left), sleep 1797.5 (2.5s left)
        # iter 2: logs 1798 (2s left), status 1799 (1s left), sleep 1800 (0s left -> break)
        with (
            patch(
                "migrate_pvc.time.time",
                side_effect=[0.0, 1680.0, 1780.0, 1797.5, 1798.0, 1799.0, 1800.0],
            ),
            self.assertRaisesRegex(
                RuntimeError, f"Migrator не завершился за {mp.MIGRATOR_TIMEOUT_S}с"
            ),
        ):
            mp.wait_for_migrator(cluster, sleep_fn=sleeps.append)

        self.assertEqual(cluster.logs_call_timeouts, [120.0, 2.0])
        self.assertEqual(cluster.jsonpath_call_timeouts, [20.0, 1.0])
        self.assertEqual(sleeps, [2.5])

    def test_wait_for_migrator_handles_status_poll_timeout(self) -> None:
        cluster = InMemoryClusterAdapter("apps", migrator_phases=["Running"])
        cluster.pod_phase_timeout = True
        with (
            patch("migrate_pvc.time.time", side_effect=[0.0, 1790.0, 1795.0]),
            self.assertRaisesRegex(
                RuntimeError, f"Migrator не завершился за {mp.MIGRATOR_TIMEOUT_S}с"
            ),
        ):
            mp.wait_for_migrator(cluster, sleep_fn=lambda _: None)
        self.assertEqual(cluster.jsonpath_call_timeouts, [5.0])

    def test_wait_for_migrator_dry_run_skips_kubectl(self) -> None:
        cluster = InMemoryClusterAdapter("apps", dry_run=True)
        mp.wait_for_migrator(cluster, sleep_fn=lambda _: None)
        self.assertEqual(cluster.events, [])

    def test_wait_pvc_bound_raises_on_timeout(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.pvcs["demo-data"] = {
            "metadata": {"name": "demo-data", "namespace": "apps"},
            "spec": {"resources": {"requests": {"storage": "10Gi"}}},
            "status": {"phase": "Pending"},
        }
        sleeps: list[float] = []
        with (
            patch("migrate_pvc.time.time", side_effect=[0.0, 1.0, 121.0]),
            self.assertRaisesRegex(RuntimeError, "не стал Bound за 120с"),
        ):
            mp._wait_pvc_bound(
                cluster, "apps", "demo-data", timeout=120, sleep_fn=sleeps.append
            )
        self.assertEqual(sleeps, [3])

    def test_main_rejects_decimal_and_fractional_target_sizes(self) -> None:
        for source_size, extra_args, expected_label in (
            ("10Gi", ["--target-size", "1.5Gi"], "Некорректный --target-size"),
            ("10Gi", ["--target-size", "10G"], "Некорректный --target-size"),
            ("10G", [], "Некорректный размер PVC"),
        ):
            with self.subTest(source=source_size, args=extra_args):
                cluster = InMemoryClusterAdapter("apps")
                cluster.add_pvc("demo-data", size=source_size, sc="local-path")
                argv = [
                    "migrate_pvc.py",
                    "--namespace",
                    "apps",
                    "--workload-type",
                    "deployment",
                    "--workload",
                    "demo",
                    "--pvc",
                    "demo-data",
                    "--yes",
                    *extra_args,
                ]
                rc, output = self._run_main(argv, cluster)
                self.assertEqual(rc, 1)
                self.assertIn(expected_label, output)
                self.assertIn("десятичные и дробные", output)
                self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))

    def test_main_error_and_cancel_branches(self) -> None:
        base_argv = [
            "migrate_pvc.py",
            "--namespace",
            "apps",
            "--workload-type",
            "deployment",
            "--workload",
            "demo",
            "--pvc",
            "demo-data",
        ]

        # cluster-info failure -> 1
        cluster_fail = InMemoryClusterAdapter("apps")
        with (
            patch.object(mp, "_AUTO_CONFIRM", False),
            patch.object(mp.sys, "argv", [*base_argv, "--yes"]),
            patch.object(mp, "Runner", return_value=cluster_fail),
            patch.object(cluster_fail, "kubectl", side_effect=RuntimeError("unreachable")),
        ):
            self.assertEqual(mp.main(), 1)

        # Decline flux suspend prompt -> 1
        cluster_suspend = InMemoryClusterAdapter("apps")
        with (
            patch.object(mp, "_AUTO_CONFIRM", False),
            patch.object(mp.sys, "argv", base_argv),
            patch.object(mp, "Runner", return_value=cluster_suspend),
            patch.object(mp.Confirm, "ask", return_value=False),
        ):
            self.assertEqual(mp.main(), 1)

        # Accept flux suspend, decline final confirm -> 0
        cluster_cancel = InMemoryClusterAdapter("apps")
        cluster_cancel.add_pvc("demo-data", size="10Gi", sc="local-path")
        with (
            patch.object(mp, "_AUTO_CONFIRM", False),
            patch.object(mp.sys, "argv", [*base_argv, "--target-size", "10Gi"]),
            patch.object(mp, "Runner", return_value=cluster_cancel),
            patch.object(mp.Confirm, "ask", side_effect=[True, False]),
        ):
            self.assertEqual(mp.main(), 0)

        # KeyboardInterrupt -> 130; unexpected Exception -> 1
        for exc, expected_rc in (
            (KeyboardInterrupt(), 130),
            (RuntimeError("boom"), 1),
        ):
            with self.subTest(exc=type(exc).__name__):
                cluster = InMemoryClusterAdapter("apps")
                cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
                with (
                    patch.object(mp, "_AUTO_CONFIRM", False),
                    patch.object(mp.sys, "argv", [*base_argv, "--yes"]),
                    patch.object(mp, "Runner", return_value=cluster),
                    patch.object(mp, "migrate_pvc", side_effect=exc),
                ):
                    self.assertEqual(mp.main(), expected_rc)

    def test_recreated_pvc_preserves_metadata_and_strips_controller_annotations(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc(
            "demo-data",
            size="10Gi",
            sc="local-path",
            labels={
                "app.kubernetes.io/managed-by": "Helm",
                "app": "demo",
            },
            annotations={
                "meta.helm.sh/release-name": "demo",
                "meta.helm.sh/release-namespace": "apps",
                "kustomize.toolkit.fluxcd.io/prune": "disabled",
                "kubectl.kubernetes.io/last-applied-configuration": (
                    '{"kind":"PersistentVolumeClaim"}'
                ),
                "pv.kubernetes.io/bind-completed": "yes",
                "pv.kubernetes.io/bound-by-controller": "yes",
                "volume.beta.kubernetes.io/storage-provisioner": "rancher.io/local-path",
                "volume.kubernetes.io/selected-node": "node-1",
            },
        )

        mp.migrate_pvc(
            cluster,
            "demo-data",
            "deployment",
            "demo",
            target_size="10Gi",
            target_sc="longhorn-low",
            sleep_fn=lambda _: None,
        )

        recreated_meta = cluster.applied_manifests["demo-data"]["metadata"]
        self.assertEqual(
            recreated_meta.get("labels"),
            {
                "app.kubernetes.io/managed-by": "Helm",
                "app": "demo",
            },
        )
        self.assertEqual(
            recreated_meta.get("annotations"),
            {
                "meta.helm.sh/release-name": "demo",
                "meta.helm.sh/release-namespace": "apps",
                "kustomize.toolkit.fluxcd.io/prune": "disabled",
            },
        )
        # Temporary PVC must not inherit Helm/Flux ownership metadata
        temp_meta = cluster.applied_manifests["demo-data-longhorn"]["metadata"]
        self.assertNotIn("labels", temp_meta)
        self.assertNotIn("annotations", temp_meta)

    def test_preexisting_temp_pvc_aborts_before_scaling_with_cleanup_hint(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        cluster.add_pvc("demo-data-longhorn", size="10Gi", sc="longhorn-low")

        with self.assertRaisesRegex(
            RuntimeError,
            r"demo-data-longhorn.*kubectl delete pvc demo-data-longhorn -n apps",
        ):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

        self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))
        self.assertIn("demo-data", cluster.pvcs)
        self.assertIn("demo-data-longhorn", cluster.pvcs)

    def test_temp_pvc_check_raises_on_non_not_found_kubectl_error(self) -> None:
        cluster = InMemoryClusterAdapter("apps")
        cluster.deployments["demo"] = {"status": {"readyReplicas": 1}}
        cluster.add_pvc("demo-data", size="10Gi", sc="local-path")
        cluster.get_pvc_returncode = 1
        cluster.get_pvc_stderr = "Error from server (Forbidden): cannot get resource"

        with self.assertRaisesRegex(RuntimeError, "Forbidden"):
            mp.migrate_pvc(
                cluster,
                "demo-data",
                "deployment",
                "demo",
                target_size="10Gi",
                target_sc="longhorn-low",
                sleep_fn=lambda _: None,
            )

        self.assertFalse(any(e.startswith("kubectl:scale") for e in cluster.events))


if __name__ == "__main__":
    unittest.main()
