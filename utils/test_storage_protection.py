#!/usr/bin/env python3
"""Contract tests for Flux prune protection and single-disk resilience of stateful storage."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from manifest_test_helpers import APPS_DIR, OPERATORS_DIR, REPO_ROOT, load_doc, load_docs

PRUNE_ANNOTATION = "kustomize.toolkit.fluxcd.io/prune"


def _load_apps_docs() -> list[tuple[Path, dict[str, Any]]]:
    results: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(APPS_DIR.rglob("*.yaml")):
        if path.name.endswith(".enc.yaml") or "patches" in path.parts or "templates" in path.parts:
            continue
        for doc in load_docs(path):
            if "kind" in doc:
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
            OPERATORS_DIR / "longhorn.yaml",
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

    def test_critical_pvcs_use_replicated_longhorn(self) -> None:
        critical = {
            ("apps", "immich-library"): APPS_DIR / "immich.yaml",
        }
        for (namespace, name), path in critical.items():
            pvc = load_doc(path, "PersistentVolumeClaim", name)
            self.assertEqual(pvc["metadata"]["namespace"], namespace)
            self.assertEqual(
                pvc["spec"].get("storageClassName"),
                "longhorn",
                f"{namespace}/{name} must use the 3-replica longhorn StorageClass",
            )

        lldap_hr = load_doc(APPS_DIR / "lldap.yaml", "HelmRelease", "lldap")
        lldap_persistence = lldap_hr["spec"]["values"]["lldap"]["persistence"]
        self.assertIs(lldap_persistence.get("enabled"), True)
        self.assertEqual(
            lldap_persistence.get("storageClass"),
            "longhorn",
            "security/lldap-data must use the 3-replica longhorn StorageClass",
        )
        pvcs_docs = load_docs(APPS_DIR / "pvcs.yaml")
        self.assertFalse(
            any(
                doc.get("kind") == "PersistentVolumeClaim"
                and (doc.get("metadata") or {}).get("name") == "lldap-data"
                for doc in pvcs_docs
            ),
            "lldap-data must not be duplicated in releases/apps/pvcs.yaml",
        )

    def test_default_storage_class_is_replicated_longhorn(self) -> None:
        longhorn_hr = load_doc(
            OPERATORS_DIR / "longhorn.yaml",
            "HelmRelease",
            "longhorn",
        )
        persistence = longhorn_hr["spec"]["values"]["persistence"]
        self.assertIs(persistence["defaultClass"], True)
        self.assertGreaterEqual(int(persistence["defaultClassReplicaCount"]), 3)
        self.assertEqual(persistence.get("reclaimPolicy"), "Retain")

        low = load_doc(
            REPO_ROOT / "clusters/my-cluster/infrastructure/storage/storageclasses.yaml",
            "StorageClass",
            "longhorn-low",
        )
        default_flag = low["metadata"]["annotations"][
            "storageclass.kubernetes.io/is-default-class"
        ]
        self.assertEqual(default_flag, "false")

    def test_longhorn_declares_scheduled_s3_backup_recurring_job(self) -> None:
        longhorn_hr = load_doc(
            OPERATORS_DIR / "longhorn.yaml",
            "HelmRelease",
            "longhorn",
        )
        self.assertNotIn(
            "defaultBackupStore",
            longhorn_hr["spec"]["values"],
            "Longhorn BackupTarget CR in apps/longhorn.yaml is the single source of truth",
        )

        backup_target = load_doc(APPS_DIR / "longhorn.yaml", "BackupTarget", "default")
        target_spec: dict[str, Any] = backup_target.get("spec") or {}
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


def _daily_cron_minute(expr: str) -> int:
    parts = expr.strip().split()
    assert len(parts) == 5, f"expected 5-field cron expression, got {expr!r}"
    minute, hour, dom, month, dow = parts
    assert (dom, month, dow) == ("*", "*", "*"), f"expected daily cron, got {expr!r}"
    return int(hour) * 60 + int(minute)


def _render_mc_backup_script(mc_cj: dict[str, Any]) -> str:
    pod_spec = mc_cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    script = str(pod_spec["containers"][0]["command"][2])
    return (
        script.replace("$${", "${")
        .replace("$$((", "$((")
        .replace("$$(", "$(")
        .replace("$$@", "$@")
    )


def _mc_backup_cronjob() -> dict[str, Any]:
    return load_doc(APPS_DIR / "minecraft-backup.yaml", "CronJob", "minecraft-backup")


class MinecraftBackupCoordinationTests(unittest.TestCase):
    def test_minecraft_pvc_opts_out_of_default_daily_backup_and_avoids_window_overlap(self) -> None:
        pvc = load_doc(APPS_DIR / "minecraft.yaml", "PersistentVolumeClaim", "minecraft-data")
        labels: dict[str, str] = (pvc.get("metadata") or {}).get("labels") or {}

        self.assertEqual(
            labels.get("recurring-job.longhorn.io/source"),
            "enabled",
            "minecraft-data PVC must enable Longhorn recurring-job label sync from PVC to Volume",
        )
        self.assertNotIn(
            "recurring-job-group.longhorn.io/default",
            labels,
            "minecraft-data PVC must not opt into the default recurring-job group",
        )
        self.assertEqual(
            labels.get("recurring-job.longhorn.io/filesystem-trim"),
            "enabled",
            "minecraft-data PVC must retain explicit filesystem-trim maintenance job",
        )
        self.assertEqual(
            labels.get("recurring-job.longhorn.io/snapshot-cleanup"),
            "enabled",
            "minecraft-data PVC must retain explicit snapshot-cleanup maintenance job",
        )

        daily_backup = load_doc(APPS_DIR / "longhorn.yaml", "RecurringJob", "daily-backup")
        self.assertIn("default", (daily_backup.get("spec") or {}).get("groups") or [])
        daily_start = _daily_cron_minute(str(daily_backup["spec"]["cron"]))

        mc_cj = _mc_backup_cronjob()
        mc_start = _daily_cron_minute(str(mc_cj["spec"]["schedule"]))
        mc_deadline_min = int(mc_cj["spec"]["jobTemplate"]["spec"]["activeDeadlineSeconds"]) // 60
        mc_end = mc_start + mc_deadline_min

        # Check non-overlap across midnight wrap as well.
        overlaps = any(
            (mc_start + offset) <= (daily_start + d_offset) < (mc_end + offset)
            for offset in (-1440, 0, 1440)
            for d_offset in (0,)
        )
        self.assertFalse(
            overlaps,
            f"daily-backup ({daily_backup['spec']['cron']}) overlaps minecraft-backup "
            f"window ({mc_cj['spec']['schedule']} + {mc_deadline_min}m)",
        )

    def test_backup_pruning_only_selects_minecraft_backups_and_skips_recurring_jobs(self) -> None:
        rendered = _render_mc_backup_script(_mc_backup_cronjob())
        self.assertIn(
            '"labels":{"app":"minecraft-backup"}',
            rendered.replace('\\"', '"'),
            "snapshotBackup POST must label created Backup CRs with app=minecraft-backup",
        )
        self.assertIn(
            "list_mc_backups",
            rendered,
            "backup pruning must use scoped list_mc_backups()",
        )
        self.assertNotIn(
            "< <(list_mc_backups",
            rendered,
            "must not swallow kubectl failures inside process substitution",
        )
        self.assertIn('BACKUPS_RAW=$(list_mc_backups "Completed")', rendered)
        self.assertIn('FAILED_BACKUPS_RAW=$(list_mc_backups "Error")', rendered)
        err_cleanup_pos = rendered.index('FAILED_BACKUPS_RAW=$(list_mc_backups "Error")')
        prune_pos = rendered.index('BACKUPS_RAW=$(list_mc_backups "Completed")')
        self.assertLess(
            err_cleanup_pos,
            prune_pos,
            "Error CR cleanup must run before completed-backup retention pruning",
        )

        fn_start = rendered.index("list_mc_backups()")
        fn_end = rendered.index("\n}\n", fn_start) + 3
        fn_def = rendered[fn_start:fn_end]

        fixture_rows = "\n".join(
            [
                "backup-mc-new|minecraft-backup||mc-snap-20270102-040000|Completed",
                "backup-mc-labeled|minecraft-backup||custom-snap-1|Completed",
                "backup-mc-legacy|||mc-snap-20261231-210003|Completed",
                "backup-foreign-on-mc-snap|other-app||mc-snap-20261229-040000|Completed",
                "backup-recurring-daily||daily-backup|daily-backup-abc|Completed",
                "backup-recurring-on-mc-snap||daily-backup|mc-snap-20261230-210003|Completed",
                "backup-recurring-spoofed|minecraft-backup|daily-backup|mc-snap-20261229-210003|Completed",
                "backup-manual-other|||pre-upgrade-snap|Completed",
                "backup-mc-err|minecraft-backup||mc-snap-20270101-040000|Error",
                "backup-mc-legacy-err|||mc-snap-20261228-210003|Error",
                "backup-foreign-err|other-app||mc-snap-20261227-040000|Error",
                "backup-recurring-err||daily-backup|daily-backup-err|Error",
                "backup-manual-err|||pre-upgrade-err|Error",
            ]
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            kubectl_stub = tmp / "kubectl"
            kubectl_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'printf "%s\\n" "$FIXTURE_ROWS"\n',
                encoding="utf-8",
            )
            kubectl_stub.chmod(0o755)
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "FIXTURE_ROWS": fixture_rows,
                "LONGHORN_NS": "longhorn-system",
                "VOL": "pvc-test",
            }
            all_proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f"{fn_def}\nlist_mc_backups\n"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(all_proc.returncode, 0, all_proc.stderr)
            self.assertEqual(
                all_proc.stdout.splitlines(),
                [
                    "backup-mc-new",
                    "backup-mc-labeled",
                    "backup-mc-legacy",
                    "backup-mc-err",
                    "backup-mc-legacy-err",
                ],
            )

            err_proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f'{fn_def}\nlist_mc_backups "Error"\n'],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(err_proc.returncode, 0, err_proc.stderr)
            self.assertEqual(
                err_proc.stdout.splitlines(),
                ["backup-mc-err", "backup-mc-legacy-err"],
            )

            # Verify kubectl failure propagates non-zero exit (not swallowed by < <(...)).
            failing_kubectl = tmp / "kubectl"
            failing_kubectl.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            failing_kubectl.chmod(0o755)
            step_lines = rendered[err_cleanup_pos:]
            prune_fail_proc = subprocess.run(
                [
                    "bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    f"{fn_def}\n"
                    "LONGHORN_NS=longhorn-system VOL=pvc-test RETAIN_BACKUPS=42 "
                    "MAX_PRUNE_PER_RUN=5 PRUNE_DELETE_TIMEOUT=120\n"
                    f"{step_lines}\n",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(
                prune_fail_proc.returncode,
                0,
                "kubectl failure during backup listing must fail instead of being swallowed",
            )

    def test_curl_failure_is_guarded_and_retried_under_pipefail(self) -> None:
        rendered = _render_mc_backup_script(_mc_backup_cronjob())
        loop_start = rendered.index('BACKUP_SUCCESS=false\n')
        loop_end = rendered.index('echo "==> 8.', loop_start)
        retry_block = rendered[loop_start:loop_end]

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            counter = tmp / "curl_count"
            curl_stub = tmp / "curl"
            curl_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f'n=$(( $(cat "{counter}" 2>/dev/null || echo 0) + 1 ))\n'
                f'echo "$n" > "{counter}"\n'
                "if [ \"$n\" -eq 1 ]; then\n"
                "  echo 'simulated 500' >&2\n"
                "  exit 22\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            curl_stub.chmod(0o755)

            kubectl_stub = tmp / "kubectl"
            kubectl_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'case "$*" in\n'
                '  *"jsonpath={range .items"*"deletionTimestamp"*) echo "backup-mc-retry " ;;\n'
                '  *"jsonpath={range .items"*) echo "" ;;\n'
                '  *"jsonpath={.status.state}"*) echo "Completed" ;;\n'
                '  *"jsonpath={.status.progress}"*) echo "100" ;;\n'
                "  *) exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            kubectl_stub.chmod(0o755)

            sleep_stub = tmp / "sleep"
            sleep_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            sleep_stub.chmod(0o755)

            env = {**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}"}
            preamble = (
                "set -euo pipefail\n"
                "LONGHORN_NS=longhorn-system VOL=pvc-test SNAP_NAME=mc-snap-test\n"
                "MAX_ATTEMPTS=3 CURL_CONNECT_TIMEOUT=1 CURL_MAX_TIME=2\n"
                "CREATE_POLL_ATTEMPTS=2 CREATE_POLL_SLEEP=0 MISSING_CR_RETRY_SLEEP=0\n"
                "POLL_SLEEP=0 MAX_STALL_TICKS=2 MAX_POLL_TICKS=3\n"
                "CLEANUP_TIMEOUT=1 RETRY_BACKOFF=0\n"
            )
            proc = subprocess.run(
                ["bash", "-c", preamble + retry_block],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(counter.read_text(encoding="utf-8").strip(), "2")

    def test_retry_and_cleanup_budget_fits_inside_active_deadline(self) -> None:
        mc_cj = _mc_backup_cronjob()
        job_spec = mc_cj["spec"]["jobTemplate"]["spec"]
        pod_spec = job_spec["template"]["spec"]

        active_deadline = int(job_spec["activeDeadlineSeconds"])
        self.assertEqual(
            job_spec.get("backoffLimit"),
            0,
            "minecraft-backup Job must not retry at the Job level "
            "(avoids a second snapshot mid-retry)",
        )
        self.assertEqual(
            pod_spec.get("restartPolicy"),
            "Never",
            "minecraft-backup Pod must not restart its container and take a second snapshot",
        )

        rendered = _render_mc_backup_script(mc_cj)

        def _const(name: str) -> int:
            match = re.search(rf"(?m)^{name}=(\d+)$", rendered)
            self.assertIsNotNone(match, f"missing numeric constant {name} in backup script")
            assert match is not None
            return int(match.group(1))

        snapshot_wait = _const("SNAPSHOT_WAIT_TIMEOUT")
        max_attempts = _const("MAX_ATTEMPTS")
        curl_connect = _const("CURL_CONNECT_TIMEOUT")
        curl_max_time = _const("CURL_MAX_TIME")
        create_poll_attempts = _const("CREATE_POLL_ATTEMPTS")
        create_poll_sleep = _const("CREATE_POLL_SLEEP")
        missing_cr_sleep = _const("MISSING_CR_RETRY_SLEEP")
        poll_sleep = _const("POLL_SLEEP")
        max_stall_ticks = _const("MAX_STALL_TICKS")
        max_poll_ticks = _const("MAX_POLL_TICKS")
        cleanup_timeout = _const("CLEANUP_TIMEOUT")
        retry_backoff = _const("RETRY_BACKOFF")
        prune_delete_timeout = _const("PRUNE_DELETE_TIMEOUT")
        max_prune_per_run = _const("MAX_PRUNE_PER_RUN")

        self.assertGreaterEqual(max_attempts, 1)
        self.assertGreater(curl_connect, 0)
        self.assertLessEqual(curl_connect, curl_max_time)
        self.assertLessEqual(
            max_stall_ticks * poll_sleep,
            max_poll_ticks * poll_sleep,
            "stall abort timeout must not exceed per-attempt poll timeout",
        )

        # Ensure the script actually wires each constant into the blocking commands/loops.
        self.assertIn('--timeout="${SNAPSHOT_WAIT_TIMEOUT}s"', rendered)
        self.assertIn('--connect-timeout "${CURL_CONNECT_TIMEOUT}"', rendered)
        self.assertIn('--max-time "${CURL_MAX_TIME}"', rendered)
        self.assertIn("for i in $(seq 1 ${CREATE_POLL_ATTEMPTS}); do", rendered)
        self.assertIn('sleep "${CREATE_POLL_SLEEP}"', rendered)
        self.assertIn('sleep "${MISSING_CR_RETRY_SLEEP}"', rendered)
        self.assertIn("for i in $(seq 1 ${MAX_POLL_TICKS}); do", rendered)
        self.assertIn('sleep "${POLL_SLEEP}"', rendered)
        self.assertIn('--timeout="${CLEANUP_TIMEOUT}s"', rendered)
        self.assertIn('sleep "${RETRY_BACKOFF}"', rendered)
        self.assertIn('--timeout="${PRUNE_DELETE_TIMEOUT}s"', rendered)
        self.assertIn('if [ "${B_TO_DELETE}" -gt "${MAX_PRUNE_PER_RUN}" ]; then', rendered)

        create_poll_budget = create_poll_attempts * create_poll_sleep
        per_attempt_worst = curl_max_time + max(
            create_poll_budget + missing_cr_sleep,
            create_poll_budget + max_poll_ticks * poll_sleep + cleanup_timeout,
        )
        worst_case_seconds = (
            snapshot_wait
            + max_attempts * per_attempt_worst
            + (max_attempts - 1) * retry_backoff
            + max_prune_per_run * prune_delete_timeout
        )
        headroom_seconds = 600
        self.assertLessEqual(
            worst_case_seconds + headroom_seconds,
            active_deadline,
            f"worst-case backup runtime ({worst_case_seconds}s) + {headroom_seconds}s headroom "
            f"exceeds activeDeadlineSeconds ({active_deadline}s)",
        )


if __name__ == "__main__":
    unittest.main()
