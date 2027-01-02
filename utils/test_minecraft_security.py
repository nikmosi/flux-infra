#!/usr/bin/env python3
"""Contract tests for Minecraft RCON secret wiring and ONLINE_MODE posture."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from manifest_test_helpers import load_doc

REPO_ROOT = Path(__file__).resolve().parent.parent
MINECRAFT_SECRET = REPO_ROOT / "clusters" / "my-cluster" / "secrets" / "minecraft.enc.yaml"
MINECRAFT_MANIFEST = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps" / "minecraft.yaml"
MINECRAFT_BACKUP_MANIFEST = (
    REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps" / "minecraft-backup.yaml"
)
MINECRAFT_SECRET_NAME = "minecraft-secrets"
MINECRAFT_RCON_KEY = "rcon-password"


def _minecraft_container() -> dict[str, object]:
    sts = load_doc(MINECRAFT_MANIFEST, "StatefulSet", "minecraft")
    containers = sts["spec"]["template"]["spec"]["containers"]
    return next(c for c in containers if c["name"] == "minecraft")


def _find_env(container: dict[str, object], name: str) -> dict[str, object]:
    env_list = container.get("env", [])
    assert isinstance(env_list, list)
    for entry in env_list:
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry
    raise AssertionError(f"env var {name!r} not found in container {container.get('name')!r}")


def _assert_rcon_secret_env(container: dict[str, object]) -> None:
    rcon_env = _find_env(container, "RCON_PASSWORD")
    assert "value" not in rcon_env, "RCON_PASSWORD must not have a plaintext value"
    value_from = rcon_env.get("valueFrom")
    assert isinstance(value_from, dict)
    secret_ref = value_from.get("secretKeyRef")
    assert secret_ref == {
        "name": MINECRAFT_SECRET_NAME,
        "key": MINECRAFT_RCON_KEY,
    }


class MinecraftSecurityTests(unittest.TestCase):
    def test_rcon_secret_is_sops_encrypted(self) -> None:
        self.assertTrue(MINECRAFT_SECRET.exists(), f"missing {MINECRAFT_SECRET}")
        doc = load_doc(MINECRAFT_SECRET, "Secret", MINECRAFT_SECRET_NAME)
        self.assertEqual(doc["metadata"]["namespace"], "apps")
        self.assertEqual(doc.get("type"), "Opaque")
        self.assertIn("sops", doc, "minecraft.enc.yaml must contain SOPS metadata")

        entries: dict[str, object] = {}
        for field in ("data", "stringData"):
            block = doc.get(field)
            if isinstance(block, dict):
                entries.update(block)

        self.assertIn(MINECRAFT_RCON_KEY, entries)
        value = str(entries[MINECRAFT_RCON_KEY])
        self.assertTrue(value.startswith("ENC["), "rcon-password must be SOPS-encrypted")

    def test_minecraft_server_reads_rcon_password_from_secret_and_hides_rcon_port(self) -> None:
        mc_container = _minecraft_container()
        _assert_rcon_secret_env(mc_container)

        ports = mc_container.get("ports", [])
        assert isinstance(ports, list)
        container_ports = {p["containerPort"] for p in ports}
        host_ports = {p.get("hostPort") for p in ports if "hostPort" in p}
        self.assertNotIn(
            25575, container_ports, "RCON port 25575 must not be declared on container"
        )
        self.assertNotIn(25575, host_ports, "RCON port 25575 must not be exposed via hostPort")

        svc = load_doc(MINECRAFT_MANIFEST, "Service", "minecraft")
        svc_ports = {p["port"] for p in svc["spec"]["ports"]}
        svc_target_ports = {p["targetPort"] for p in svc["spec"]["ports"]}
        self.assertNotIn(25575, svc_ports, "RCON port 25575 must not be exposed on Service")
        self.assertNotIn(25575, svc_target_ports, "RCON port 25575 must not be targeted by Service")

    def test_backup_job_authenticates_rcon_from_secret_without_argv_leak(self) -> None:
        cronjob = load_doc(MINECRAFT_BACKUP_MANIFEST, "CronJob", "minecraft-backup")
        container = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        _assert_rcon_secret_env(container)

        script = str(container["command"][2])
        self.assertNotIn("--password", script, "must not pass RCON password on argv")
        self.assertIn("rcon_exec save-off", script)
        self.assertIn('rcon_exec "save-all flush"', script)
        self.assertRegex(script, r"(?m)^trap '.*rcon_exec save-on \|\| true' EXIT$")
        self.assertRegex(script, r"(?m)^rcon_exec save-on$")

        # Simulate Flux postBuild unescaping ($$ -> $) and verify rcon_exec behavior.
        rendered = script.replace("$${", "${").replace("$$@", "$@")
        fn_start = rendered.index("rcon_exec()")
        fn_end = rendered.index("\n}\n", fn_start) + 3
        fn_def = rendered[fn_start:fn_end]

        secret_value = "s3cr3t-with-special-$chars-and-spaces"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            kubectl_stub = tmp / "kubectl"
            kubectl_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'printf "ARGV:%s\\n" "$*" > "$CAPTURE_FILE"\n'
                'while [ "$#" -gt 0 ] && [ "$1" != "--" ]; do shift; done\n'
                "shift\n"
                'exec "$@"\n',
                encoding="utf-8",
            )
            kubectl_stub.chmod(0o755)

            rcon_stub = tmp / "rcon-cli"
            rcon_stub.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                'printf "ENV:%s\\n" "${RCON_PASSWORD:-}" >> "$CAPTURE_FILE"\n'
                'printf "CMD:%s\\n" "$*" >> "$CAPTURE_FILE"\n',
                encoding="utf-8",
            )
            rcon_stub.chmod(0o755)

            capture = tmp / "capture.txt"
            env = {
                **os.environ,
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "CAPTURE_FILE": str(capture),
                "NAMESPACE": "apps",
                "POD": "minecraft-0",
                "RCON_PASSWORD": secret_value,
            }
            proc = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", f'{fn_def}\nrcon_exec "save-all flush"\n'],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"rcon_exec failed: {proc.stderr}")
            self.assertNotIn(secret_value, proc.stdout, "RCON password leaked to stdout")
            self.assertNotIn(secret_value, proc.stderr, "RCON password leaked to stderr")
            output = capture.read_text(encoding="utf-8")
            argv_line = next(line for line in output.splitlines() if line.startswith("ARGV:"))
            self.assertNotIn(secret_value, argv_line, "RCON password leaked into kubectl argv")
            self.assertIn(f"ENV:{secret_value}", output)
            self.assertIn("CMD:save-all flush", output)

    def test_online_mode_posture_has_whitelist_and_documented_rationale(self) -> None:
        mc_container = _minecraft_container()

        self.assertEqual(_find_env(mc_container, "ONLINE_MODE").get("value"), "FALSE")
        self.assertEqual(_find_env(mc_container, "ENABLE_WHITELIST").get("value"), "TRUE")
        self.assertEqual(_find_env(mc_container, "ENFORCE_WHITELIST").get("value"), "TRUE")

        text = MINECRAFT_MANIFEST.read_text(encoding="utf-8")
        self.assertIn("ONLINE_MODE=FALSE decision:", text)
        self.assertIn("offline v3 UUID", text)
        self.assertIn("spoofing", text)

    def test_backup_role_uses_least_privilege_resource_names(self) -> None:
        role = load_doc(MINECRAFT_BACKUP_MANIFEST, "Role", "minecraft-backup-apps")
        self.assertEqual(role["metadata"]["namespace"], "apps")

        rules_by_resource = {}
        for rule in role["rules"]:
            self.assertNotIn("list", rule["verbs"], f"unnecessary list verb in rule: {rule}")
            for resource in rule["resources"]:
                rules_by_resource[resource] = rule

        self.assertEqual(rules_by_resource["pods"].get("resourceNames"), ["minecraft-0"])
        self.assertEqual(set(rules_by_resource["pods"]["verbs"]), {"get"})

        self.assertEqual(rules_by_resource["pods/exec"].get("resourceNames"), ["minecraft-0"])
        self.assertEqual(set(rules_by_resource["pods/exec"]["verbs"]), {"create", "get"})

        self.assertEqual(
            rules_by_resource["persistentvolumeclaims"].get("resourceNames"),
            ["minecraft-data"],
        )
        self.assertEqual(set(rules_by_resource["persistentvolumeclaims"]["verbs"]), {"get"})


if __name__ == "__main__":
    unittest.main()
