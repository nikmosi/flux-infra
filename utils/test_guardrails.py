#!/usr/bin/env python3
"""Black-box CLI tests for secret guardrails and shared validation scripts."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARDRAIL_SCRIPT = REPO_ROOT / "scripts" / "check-secret-guardrails.sh"
VALIDATE_RENDERED_SCRIPT = REPO_ROOT / "scripts" / "validate-rendered.sh"
VALIDATE_KUBERNETES_SCRIPT = REPO_ROOT / "scripts" / "validate-kubernetes.sh"
VALIDATE_KUSTOMIZE_SCRIPT = REPO_ROOT / "scripts" / "validate-kustomize.sh"


def _run_guardrail(*paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(GUARDRAIL_SCRIPT), *(str(p) for p in paths)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


class SecretGuardrailTests(unittest.TestCase):
    def test_rejects_plaintext_secret_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "plaintext-secret.yaml"
            fixture.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: leaked\n"
                "stringData:\n"
                "  token: super-secret\n",
                encoding="utf-8",
            )
            result = _run_guardrail(fixture)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("plaintext-secret.yaml", result.stderr + result.stdout)

    def test_rejects_unencrypted_last_applied_configuration_in_sops_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "leaked-annotation.enc.yaml"
            fixture.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: leaked\n"
                "  annotations:\n"
                "    kubectl.kubernetes.io/last-applied-configuration: "
                '\'{"stringData":{"token":"plain"}}\'\n'
                "stringData:\n"
                "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  version: 3.13.1\n",
                encoding="utf-8",
            )
            result = _run_guardrail(fixture)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("last-applied-configuration", result.stderr + result.stdout)

    def test_rejects_unencrypted_secret_data_in_sops_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "partial.enc.yaml"
            fixture.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: partial\n"
                "stringData:\n"
                "  token: plaintext-oops\n"
                "sops:\n"
                "  version: 3.13.1\n",
                encoding="utf-8",
            )
            result = _run_guardrail(fixture)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("partial.enc.yaml", result.stderr + result.stdout)

    def test_accepts_properly_encrypted_sops_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "valid.enc.yaml"
            fixture.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: valid\n"
                "stringData:\n"
                "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  version: 3.13.1\n",
                encoding="utf-8",
            )
            result = _run_guardrail(fixture)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_accepts_secret_references_and_rejects_multidoc_plaintext_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ref_file = Path(tmp) / "helmrelease.yaml"
            ref_file.write_text(
                "apiVersion: helm.toolkit.fluxcd.io/v2\n"
                "kind: HelmRelease\n"
                "metadata:\n"
                "  name: app\n"
                "spec:\n"
                "  valuesFrom:\n"
                "    - kind: Secret\n"
                "      name: app-secret\n",
                encoding="utf-8",
            )
            self.assertEqual(_run_guardrail(ref_file).returncode, 0)

            multidoc = Path(tmp) / "multidoc.yaml"
            multidoc.write_text(
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: cm\n"
                "---\n"
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: hidden\n"
                "data:\n"
                "  k: c2VjcmV0\n",
                encoding="utf-8",
            )
            result = _run_guardrail(multidoc)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_repository_passes_guardrail(self) -> None:
        result = _run_guardrail()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SharedValidatorTests(unittest.TestCase):
    def test_validate_rendered_accepts_valid_manifest_and_respects_schema_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            schema_dir = Path(tmp) / "schemas"
            schema_dir.mkdir()
            manifest = Path(tmp) / "cm.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\ndata:\n  a: b\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["CRD_SCHEMA_LOCATION"] = (
                f"{schema_dir}/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json"
            )
            result = subprocess.run(
                [str(VALIDATE_RENDERED_SCRIPT), str(manifest)],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_rendered_rejects_invalid_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "bad.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: bad\nunknownField: true\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [str(VALIDATE_RENDERED_SCRIPT), str(manifest)],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_kubernetes_skips_encrypted_templates_and_patches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel in (
                "clusters/app/secret.enc.yaml",
                "clusters/app/templates/broken.yaml",
                "clusters/app/patches/patch.yaml",
            ):
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("not: [valid: k8s\n", encoding="utf-8")
            good = root / "clusters/app/cm.yaml"
            good.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: ok\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    str(VALIDATE_KUBERNETES_SCRIPT),
                    str(root / "clusters/app/secret.enc.yaml"),
                    str(root / "clusters/app/templates/broken.yaml"),
                    str(root / "clusters/app/patches/patch.yaml"),
                    str(good),
                ],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_kustomize_builds_overlay_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            overlay = root / "clusters/demo"
            overlay.mkdir(parents=True)
            (overlay / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\n",
                encoding="utf-8",
            )
            (overlay / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - cm.yaml\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [str(VALIDATE_KUSTOMIZE_SCRIPT)],
                cwd=root,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
