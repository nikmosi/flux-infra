#!/usr/bin/env python3
"""Black-box CLI tests for secret guardrails and shared validation scripts."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARDRAIL_SCRIPT = REPO_ROOT / "scripts" / "check-secret-guardrails.sh"
VALIDATE_RENDERED_SCRIPT = REPO_ROOT / "scripts" / "validate-rendered.sh"
VALIDATE_KUBERNETES_SCRIPT = REPO_ROOT / "scripts" / "validate-kubernetes.sh"
VALIDATE_KUSTOMIZE_SCRIPT = REPO_ROOT / "scripts" / "validate-kustomize.sh"
TRUFFLEHOG_PRE_PUSH_SCRIPT = REPO_ROOT / "scripts" / "run-trufflehog-pre-push.sh"
VALIDATE_FLUX_SCRIPT = REPO_ROOT / "scripts" / "validate-flux.sh"
PRE_COMMIT_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"


def _run_script(
    script: Path,
    *args: Path | str,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(script), *(str(a) for a in args)],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_guardrail(*paths: Path) -> subprocess.CompletedProcess[str]:
    return _run_script(GUARDRAIL_SCRIPT, *paths)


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

    def test_rejects_trailing_or_multiline_plaintext_after_enc_in_secret_values(self) -> None:
        cases = (
            (
                "trailing.enc.yaml",
                "stringData:\n"
                "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str] leaked\n",
            ),
            (
                "multiline.enc.yaml",
                "stringData:\n"
                "  token: |\n"
                "    ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "    leaked-plaintext\n",
            ),
            (
                "bare-prefix.enc.yaml",
                "data:\n"
                "  token: ENC[not-valid-sops\n",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in cases:
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(
                        "apiVersion: v1\n"
                        "kind: Secret\n"
                        "metadata:\n"
                        "  name: partial\n"
                        f"{payload}"
                        "sops:\n"
                        "  version: 3.13.1\n",
                        encoding="utf-8",
                    )
                    result = _run_guardrail(fixture)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(name, result.stderr + result.stdout)

    def test_rejects_trailing_or_multiline_plaintext_after_enc_in_last_applied(self) -> None:
        cases = (
            (
                "trailing-annotation.enc.yaml",
                "    kubectl.kubernetes.io/last-applied-configuration: "
                "ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str] leaked\n",
            ),
            (
                "multiline-annotation.enc.yaml",
                "    kubectl.kubernetes.io/last-applied-configuration: |\n"
                "      ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "      leaked-plaintext\n",
            ),
            (
                "bare-prefix-annotation.enc.yaml",
                "    kubectl.kubernetes.io/last-applied-configuration: ENC[not-valid-sops\n",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for name, annotation in cases:
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(
                        "apiVersion: v1\n"
                        "kind: Secret\n"
                        "metadata:\n"
                        "  name: leaked\n"
                        "  annotations:\n"
                        f"{annotation}"
                        "stringData:\n"
                        "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                        "sops:\n"
                        "  version: 3.13.1\n",
                        encoding="utf-8",
                    )
                    result = _run_guardrail(fixture)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("last-applied-configuration", result.stderr + result.stdout)

    def test_rejects_non_map_secret_payload_in_sops_secret(self) -> None:
        cases = (
            ("scalar-data.enc.yaml", "data: plaintext-secret\n"),
            ("list-data.enc.yaml", "data:\n  - plaintext-secret\n"),
            ("scalar-stringdata.enc.yaml", "stringData: plaintext-secret\n"),
            ("list-stringdata.enc.yaml", "stringData:\n  - plaintext-secret\n"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for name, payload in cases:
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(
                        "apiVersion: v1\n"
                        "kind: Secret\n"
                        "metadata:\n"
                        "  name: malformed\n"
                        f"{payload}"
                        "sops:\n"
                        "  version: 3.13.1\n",
                        encoding="utf-8",
                    )
                    result = _run_guardrail(fixture)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(name, result.stderr + result.stdout)

            null_payload = Path(tmp) / "null-payload.enc.yaml"
            null_payload.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: empty\n"
                "data: null\n"
                "stringData:\n"
                "sops:\n"
                "  version: 3.13.1\n",
                encoding="utf-8",
            )
            result = _run_guardrail(null_payload)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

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

    def test_ci_pins_trufflehog_action_to_full_commit_sha_with_version_comment(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8")
        self.assertRegex(
            ci_text,
            r"(?m)^\s*uses:\s*trufflesecurity/trufflehog@[0-9a-f]{40}\s+#\s*v\d+\.\d+\.\d+\s*$",
            "CI must pin trufflesecurity/trufflehog to a 40-char commit SHA with a version comment",
        )

    def test_ci_pins_yamllint_and_kubernetes_validate_versions(self) -> None:
        ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yaml").read_text("utf-8"))
        validate_job = ci["jobs"]["validate"]
        env = validate_job["env"]
        install_step = next(
            step["run"]
            for step in validate_job["steps"]
            if step["name"] == "Install validation tools"
        )
        for env_key, pkg in (
            ("YAMLLINT_VERSION", "yamllint"),
            ("KUBERNETES_VALIDATE_VERSION", "kubernetes-validate"),
        ):
            self.assertIn(env_key, env, f"CI validate job must define {env_key}")
            self.assertRegex(str(env[env_key]), r"^\d+\.\d+\.\d+$")
            self.assertIn(f'uv tool install "{pkg}==${{{env_key}}}"', install_step)

    def test_ci_commit_author_check_fails_closed_on_git_log_error(self) -> None:
        ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yaml").read_text("utf-8"))
        script = next(
            step["run"]
            for step in ci["jobs"]["secrets"]["steps"]
            if step["name"] == "Check commit authors"
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_AUTHOR_NAME": "Real User",
                "GIT_AUTHOR_EMAIL": "real@xinfra.ru",
                "GIT_COMMITTER_NAME": "Real User",
                "GIT_COMMITTER_EMAIL": "real@xinfra.ru",
            }
            def run_git(*args: str, git_env: dict[str, str] = env) -> None:
                subprocess.run(
                    ["git", *args],
                    cwd=repo,
                    env=git_env,
                    check=True,
                    capture_output=True,
                )

            def run_check(event: str, base_ref: str = "") -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", "-c", textwrap.dedent(script)],
                    cwd=repo,
                    env={
                        **env,
                        "GITHUB_EVENT_NAME": event,
                        "GITHUB_BASE_REF": base_ref,
                        "GITHUB_BEFORE": "",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )

            run_git("init", "-b", "main")
            (repo / "a.txt").write_text("one\n", encoding="utf-8")
            run_git("add", "a.txt")
            run_git("commit", "-m", "init")

            bad_ref_result = run_check("pull_request", base_ref="nonexistent")
            self.assertNotEqual(
                bad_ref_result.returncode,
                0,
                "commit-author check must fail when git log range is invalid",
            )

            (repo / "a.txt").write_text("two\n", encoding="utf-8")
            run_git("add", "a.txt")
            run_git("commit", "-m", "second")
            clean_result = run_check("workflow_dispatch")
            self.assertEqual(clean_result.returncode, 0, clean_result.stdout + clean_result.stderr)

            (repo / "a.txt").write_text("three\n", encoding="utf-8")
            run_git("add", "a.txt")
            run_git(
                "commit",
                "-m",
                "placeholder",
                git_env={
                    **env,
                    "GIT_AUTHOR_NAME": "Test User",
                    "GIT_AUTHOR_EMAIL": "test@example.com",
                },
            )
            placeholder_result = run_check("workflow_dispatch")
            self.assertNotEqual(placeholder_result.returncode, 0)
            self.assertIn("placeholder commit author", placeholder_result.stderr)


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
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_rendered_enables_kubeconform_schema_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub_bin = root / "bin"
            stub_bin.mkdir()
            log_file = root / "kubeconform.args"
            cache_dir = root / "schema-cache"
            stub = stub_bin / "kubeconform"
            stub.write_text(
                f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(log_file)!r}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            manifest = root / "cm.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env['PATH']}"
            env["KUBECONFORM_CACHE_DIR"] = str(cache_dir)
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(
                cache_dir.is_dir(),
                "cache directory must be created before kubeconform runs",
            )
            args = log_file.read_text(encoding="utf-8")
            self.assertIn(f"-cache {cache_dir}", args)

    def test_validate_rendered_accepts_multiple_files_without_leading_separator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.yaml"
            second = Path(tmp) / "second.yaml"
            first.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: first",
                encoding="utf-8",
            )
            second.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: second\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, first, second)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_rendered_rejects_invalid_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "bad.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: bad\nunknownField: true\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest)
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
            result = _run_script(
                VALIDATE_KUBERNETES_SCRIPT,
                root / "clusters/app/secret.enc.yaml",
                root / "clusters/app/templates/broken.yaml",
                root / "clusters/app/patches/patch.yaml",
                good,
                cwd=root,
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
            result = _run_script(VALIDATE_KUSTOMIZE_SCRIPT, cwd=root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_kustomize_fails_on_broken_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            overlay = root / "clusters/demo"
            overlay.mkdir(parents=True)
            (overlay / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - missing.yaml\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_KUSTOMIZE_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("missing.yaml", result.stderr)

    def test_validate_flux_discovers_multi_document_stages_and_skips_external_source(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            infra = root / "clusters/demo/infra"
            infra.mkdir(parents=True)
            (infra / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: infra\n",
                encoding="utf-8",
            )
            (infra / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - cm.yaml\n",
                encoding="utf-8",
            )

            sources = root / "clusters/demo/sources"
            sources.mkdir(parents=True)
            (sources / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: source-cm\n",
                encoding="utf-8",
            )

            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "stages.yaml").write_text(
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: infra\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/infra\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: sources\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/sources\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: external-repo\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/missing-in-this-repo\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-private\n"
                "---\n"
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: oci-source\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/missing-oci-path\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: OCIRepository\n"
                "    name: flux-system\n",
                encoding="utf-8",
            )

            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Validated 2 Flux Kustomization(s).", result.stdout)

    def test_validate_flux_fails_when_declared_path_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "stages.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: broken-stage\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/does-not-exist\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("missing path", result.stderr)

    def test_validate_flux_fails_on_empty_spec_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "stages.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: empty-path-stage\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                '  path: ""\n'
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("empty spec.path", result.stderr)

    def test_validate_flux_fails_when_no_local_kustomizations_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "clusters/demo"
            app_dir.mkdir(parents=True)
            (app_dir / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: lonely\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("No local Flux Kustomization", result.stderr)

    def test_validate_flux_fails_closed_on_malformed_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            infra = root / "clusters/demo/infra"
            infra.mkdir(parents=True)
            (infra / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: infra\n",
                encoding="utf-8",
            )

            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "valid.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: infra\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/infra\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n",
                encoding="utf-8",
            )
            (stages_dir / "broken.yaml").write_text(
                "metadata:\n  name: [unterminated\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_validate_flux_skips_duplicate_standalone_flux_crd_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub_bin = root / "bin"
            stub_bin.mkdir()
            log_file = root / "kubeconform.calls"
            stub = stub_bin / "kubeconform"
            stub.write_text(
                f"#!/usr/bin/env bash\nprintf 'call\\n' >> {str(log_file)!r}\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)

            infra = root / "clusters/demo/infra"
            infra.mkdir(parents=True)
            (infra / "cm.yaml").write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: infra\n",
                encoding="utf-8",
            )
            (infra / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "resources:\n"
                "  - cm.yaml\n",
                encoding="utf-8",
            )
            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "stages.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n"
                "metadata:\n"
                "  name: infra\n"
                "  namespace: flux-system\n"
                "spec:\n"
                "  interval: 10m\n"
                "  path: ./clusters/demo/infra\n"
                "  prune: true\n"
                "  sourceRef:\n"
                "    kind: GitRepository\n"
                "    name: flux-system\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env['PATH']}"
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(calls), 1, f"expected 1 validation pass, got {len(calls)}")

    def test_pre_commit_hooks_cover_cluster_manifests_and_capital_k_kustomization(
        self,
    ) -> None:
        if not PRE_COMMIT_CONFIG.exists():
            self.skipTest(".pre-commit-config.yaml not generated outside devenv shell")
        config = yaml.safe_load(PRE_COMMIT_CONFIG.read_text(encoding="utf-8"))
        hooks = {
            hook["id"]: hook
            for repo in config["repos"]
            for hook in repo["hooks"]
        }

        def matches(hook_id: str, path: str) -> bool:
            hook = hooks[hook_id]
            return bool(re.search(hook["files"], path)) and not bool(
                re.search(hook["exclude"], path)
            )

        for hook_id in ("kustomize-build", "observability-manifests"):
            self.assertTrue(
                matches(hook_id, "clusters/my-cluster/infrastructure/cilium/helm.yaml"),
                f"{hook_id} should trigger on non-encrypted cluster manifests",
            )
            self.assertTrue(
                matches(hook_id, "clusters/my-cluster/releases/apps/app.yml"),
                f"{hook_id} should trigger on .yml cluster manifests",
            )
            self.assertTrue(
                matches(hook_id, "clusters/my-cluster/Kustomization"),
                f"{hook_id} should trigger on capital-K Kustomization files",
            )
            self.assertFalse(
                matches(hook_id, "clusters/my-cluster/secrets/app.enc.yaml"),
                f"{hook_id} must exclude SOPS-encrypted manifests",
            )
            self.assertFalse(
                matches(hook_id, "clusters/my-cluster/secrets/app.enc.yml"),
                f"{hook_id} must exclude .enc.yml manifests",
            )

        self.assertTrue(
            matches("observability-manifests", "utils/verify_observability.py"),
            "observability-manifests should trigger on utils/verify_observability.py",
        )

        for path in (
            "clusters/my-cluster/infrastructure/cilium/helm.yaml",
            "clusters/my-cluster/releases/apps/app.yml",
            "clusters/my-cluster/Kustomization",
            "clusters/my-cluster/secrets/app.enc.yaml",
            ".github/workflows/ci.yaml",
        ):
            self.assertTrue(
                matches("python-utils", path),
                f"python-utils should trigger on {path}",
            )


class TruffleHogPrePushTests(unittest.TestCase):
    @staticmethod
    def _clean_git_env() -> dict[str, str]:
        return {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("GIT_") and k != "PRE_COMMIT_FROM_REF"
        }

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env=self._clean_git_env(),
        )
        return proc.stdout.strip()

    def _init_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        self._git(path, "init", "-b", "main")
        self._git(path, "config", "user.name", "Test User")
        self._git(path, "config", "user.email", "test@example.com")

    def _run_trufflehog_stub(
        self,
        root: Path,
        repo: Path,
        extra_env: dict[str, str] | None = None,
    ) -> list[str]:
        args_file = root / "trufflehog-args.txt"
        stub = root / "fake-trufflehog.sh"
        stub.write_text(
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {args_file!s}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = self._clean_git_env()
        env["TRUFFLEHOG_BIN"] = str(stub)
        if extra_env:
            env.update(extra_env)
        result = _run_script(TRUFFLEHOG_PRE_PUSH_SCRIPT, cwd=repo, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return args_file.read_text(encoding="utf-8").splitlines()

    def test_scans_all_commits_since_upstream_merge_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            origin.mkdir()
            self._git(origin, "init", "--bare", "-b", "main")

            repo = root / "repo"
            self._init_repo(repo)
            self._git(repo, "remote", "add", "origin", str(origin))

            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "chore: base")
            base_sha = self._git(repo, "rev-parse", "HEAD")
            self._git(repo, "push", "-u", "origin", "main")

            (repo / "file.txt").write_text("commit 2\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feat: second")

            (repo / "file.txt").write_text("commit 3\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feat: third")

            self.assertEqual(
                self._run_trufflehog_stub(root, repo),
                ["git", "file://.", "--since-commit", base_sha, "--fail"],
            )

    def test_scans_all_commits_on_new_branch_without_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            origin.mkdir()
            self._git(origin, "init", "--bare", "-b", "main")

            repo = root / "repo"
            self._init_repo(repo)
            self._git(repo, "remote", "add", "origin", str(origin))

            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "chore: base")
            base_sha = self._git(repo, "rev-parse", "HEAD")
            self._git(repo, "push", "-u", "origin", "main")

            self._git(repo, "checkout", "-b", "feat/new-branch")
            (repo / "file.txt").write_text("branch commit 1\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feat: first on branch")
            first_branch_sha = self._git(repo, "rev-parse", "HEAD")

            (repo / "file.txt").write_text("branch commit 2\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feat: second on branch")

            self.assertEqual(
                self._run_trufflehog_stub(
                    root,
                    repo,
                    extra_env={"PRE_COMMIT_FROM_REF": "0" * 40},
                ),
                ["git", "file://.", "--since-commit", base_sha, "--fail"],
            )
            self.assertEqual(
                self._run_trufflehog_stub(
                    root,
                    repo,
                    extra_env={"PRE_COMMIT_FROM_REF": first_branch_sha},
                ),
                ["git", "file://.", "--since-commit", first_branch_sha, "--fail"],
            )

    def test_falls_back_to_head_parent_when_no_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            self._init_repo(repo)

            (repo / "file.txt").write_text("first\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "chore: first")
            first_sha = self._git(repo, "rev-parse", "HEAD")

            (repo / "file.txt").write_text("second\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "feat: second")

            self.assertEqual(
                self._run_trufflehog_stub(root, repo),
                ["git", "file://.", "--since-commit", first_sha, "--fail"],
            )

    def test_falls_back_to_full_scan_in_single_commit_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            self._init_repo(repo)

            (repo / "file.txt").write_text("only\n", encoding="utf-8")
            self._git(repo, "add", ".")
            self._git(repo, "commit", "-m", "chore: initial")

            self.assertEqual(
                self._run_trufflehog_stub(root, repo),
                ["git", "file://.", "--fail"],
            )


if __name__ == "__main__":
    unittest.main()
