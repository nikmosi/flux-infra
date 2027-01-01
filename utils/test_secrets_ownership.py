#!/usr/bin/env python3
"""Contract tests for GitOps Secret ownership and MCP bootstrap readiness."""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SECRETS_DIR = REPO_ROOT / "clusters" / "my-cluster" / "secrets"
MCP_DIR = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps" / "mcp"

CONTROLLER_MANAGED_SECRETS = {
    ("networking", "cert-manager-webhook-ca"),
    ("monitoring", "kube-prometheus-stack-admission"),
    ("monitoring", "alertmanager-kube-prometheus-stack-alertmanager-cluster-tls-config"),
    ("monitoring", "alertmanager-kube-prometheus-stack-alertmanager-generated"),
    ("monitoring", "alertmanager-kube-prometheus-stack-alertmanager-tls-assets-0"),
    ("monitoring", "alertmanager-kube-prometheus-stack-alertmanager-web-config"),
    ("monitoring", "prometheus-kube-prometheus-stack-prometheus"),
    (
        "monitoring",
        "prometheus-kube-prometheus-stack-prometheus-thanos-prometheus-http-client-file",
    ),
    ("monitoring", "prometheus-kube-prometheus-stack-prometheus-tls-assets-0"),
    ("monitoring", "prometheus-kube-prometheus-stack-prometheus-web-config"),
}


def _collect_secret_manifests() -> dict[tuple[str, str], tuple[Path, dict[str, Any]]]:
    secrets: dict[tuple[str, str], tuple[Path, dict[str, Any]]] = {}
    for path in sorted(SECRETS_DIR.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(doc, dict) or doc.get("kind") != "Secret":
                continue
            meta = doc.get("metadata")
            if not isinstance(meta, dict):
                continue
            ns = str(meta.get("namespace", ""))
            name = str(meta.get("name", ""))
            secrets[(ns, name)] = (path, doc)
    return secrets


def _collect_mcp_secret_refs() -> tuple[set[str], dict[tuple[str, str], set[str]]]:
    deployments: set[str] = set()
    refs: dict[tuple[str, str], set[str]] = {}
    for overlay in sorted(MCP_DIR.iterdir()):
        if not overlay.is_dir() or overlay.name == "base":
            continue
        if not (overlay / "kustomization.yaml").exists():
            continue
        result = subprocess.run(
            ["kustomize", "build", str(overlay)],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(f"kustomize build {overlay} failed:\n{result.stderr}")
        for doc in yaml.safe_load_all(result.stdout):
            if not isinstance(doc, dict) or doc.get("kind") != "Deployment":
                continue
            meta = doc.get("metadata", {})
            ns = str(meta.get("namespace", ""))
            deployments.add(str(meta.get("name", "")))
            containers = (
                doc.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
            for container in containers:
                for env in container.get("env", []):
                    key_ref = env.get("valueFrom", {}).get("secretKeyRef")
                    if isinstance(key_ref, dict):
                        target = (ns, str(key_ref["name"]))
                        refs.setdefault(target, set()).add(str(key_ref["key"]))
    return deployments, refs


class SecretsOwnershipTests(unittest.TestCase):
    def test_no_controller_managed_secrets_in_gitops(self) -> None:
        present = set(_collect_secret_manifests()) & CONTROLLER_MANAGED_SECRETS
        self.assertEqual(
            sorted(present),
            [],
            f"controller-managed secrets must not be reconciled by Flux: {sorted(present)}",
        )

    def test_mcp_secret_refs_backed_by_sops_manifests(self) -> None:
        secrets = _collect_secret_manifests()
        deployments, refs = _collect_mcp_secret_refs()
        self.assertEqual(
            deployments,
            {"forgejo-mcp", "grep-mcp", "homebox-mcp"},
            f"unexpected MCP deployments discovered: {sorted(deployments)}",
        )
        for target, required_keys in sorted(refs.items()):
            self.assertIn(
                target,
                set(secrets),
                f"MCP secret {target[0]}/{target[1]} missing from clusters/my-cluster/secrets/",
            )
            path, doc = secrets[target]
            self.assertIn("sops", doc, f"{path} is missing SOPS metadata")
            entries: dict[str, Any] = {}
            for field in ("data", "stringData"):
                block = doc.get(field)
                if isinstance(block, dict):
                    entries.update(block)
            missing_keys = sorted(required_keys - set(entries))
            self.assertEqual(
                missing_keys,
                [],
                f"{path} missing required MCP keys {missing_keys}",
            )
            for key in sorted(required_keys):
                self.assertTrue(
                    str(entries[key]).startswith("ENC["),
                    f"{path} key {key!r} is not SOPS-encrypted",
                )


if __name__ == "__main__":
    unittest.main()
