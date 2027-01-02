#!/usr/bin/env python3
"""Black-box CLI tests for secret guardrails and shared validation scripts."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_test_helpers import REPO_ROOT, clean_git_env, run_git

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


def _clean_git_env() -> dict[str, str]:
    return clean_git_env("PRE_COMMIT_FROM_REF")


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return run_git(repo, *args, env=env, exclude_env=("PRE_COMMIT_FROM_REF",))


def _load_ci() -> dict[str, Any]:
    return yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "ci.yaml").read_text(encoding="utf-8")
    )


def _ci_step_run(ci: dict[str, Any], job_name: str, step_name: str) -> str:
    return next(
        step["run"]
        for step in ci["jobs"][job_name]["steps"]
        if step["name"] == step_name
    )


def _make_kubeconform_stub_env(root: Path, log_file: Path) -> dict[str, str]:
    stub_bin = root / "bin"
    stub_bin.mkdir()
    stub = stub_bin / "kubeconform"
    stub.write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {shlex.quote(str(log_file))}\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{stub_bin}:{env['PATH']}"
    return env


def _write_counting_yq_stub(bin_dir: Path, log_file: Path) -> None:
    real_yq = shutil.which("yq")
    assert real_yq is not None, "yq must be on PATH"
    stub_yq = bin_dir / "yq"
    stub_yq.write_text(
        "#!/usr/bin/env bash\n"
        f"printf 'call\\n' >> {shlex.quote(str(log_file))}\n"
        f"exec {shlex.quote(real_yq)} \"$@\"\n",
        encoding="utf-8",
    )
    stub_yq.chmod(0o755)


def _flux_kustomization_yaml(name: str, path: str) -> str:
    return (
        "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
        "kind: Kustomization\n"
        "metadata:\n"
        f"  name: {name}\n"
        "  namespace: flux-system\n"
        "spec:\n"
        "  interval: 10m\n"
        f'  path: "{path}"\n'
        "  prune: true\n"
        "  sourceRef:\n"
        "    kind: GitRepository\n"
        "    name: flux-system\n"
    )


class SecretGuardrailTests(unittest.TestCase):
    def test_rejects_unencrypted_non_secret_enc_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("config.enc.yaml", "values.enc.yml"):
                fixture = root / name
                fixture.write_text(
                    "apiVersion: v1\n"
                    "kind: ConfigMap\n"
                    "metadata:\n"
                    "  name: plain-in-enc-file\n"
                    "data:\n"
                    "  key: value\n",
                    encoding="utf-8",
                )
                result = _run_guardrail(fixture)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(name, result.stderr + result.stdout)
                self.assertIn("sops", (result.stderr + result.stdout).lower())

            multidoc = root / "mixed.enc.yaml"
            multidoc.write_text(
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: encrypted\n"
                "data:\n"
                "  key: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  version: 3.13.1\n"
                "---\n"
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: unencrypted-second-doc\n"
                "data:\n"
                "  key: plaintext\n",
                encoding="utf-8",
            )
            result = _run_guardrail(multidoc)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("mixed.enc.yaml", result.stderr + result.stdout)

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

    def test_rejects_plaintext_secrets_inside_list_and_secret_list(self) -> None:
        cases = (
            (
                "list-secret.yaml",
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: ConfigMap\n"
                "    metadata:\n"
                "      name: cm\n"
                "  - apiVersion: v1\n"
                "    kind: Secret\n"
                "    metadata:\n"
                "      name: leaked-in-list\n"
                "    stringData:\n"
                "      token: super-secret\n",
            ),
            (
                "nested-list-secret.yaml",
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: List\n"
                "    items:\n"
                "      - apiVersion: v1\n"
                "        kind: Secret\n"
                "        metadata:\n"
                "          name: deeply-leaked\n"
                "        data:\n"
                "          token: c2VjcmV0\n",
            ),
            (
                "secret-list.yaml",
                "apiVersion: v1\n"
                "kind: SecretList\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: Secret\n"
                "    metadata:\n"
                "      name: leaked-in-secretlist\n"
                "    data:\n"
                "      token: c2VjcmV0\n",
            ),
            (
                "secret-list-implicit-kind.yaml",
                "apiVersion: v1\n"
                "kind: SecretList\n"
                "items:\n"
                "  - metadata:\n"
                "      name: implicit-secret\n"
                "    stringData:\n"
                "      token: super-secret\n",
            ),
            (
                "sops-list-unencrypted-secret.enc.yaml",
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: Secret\n"
                "    metadata:\n"
                "      name: partial-list-secret\n"
                "    stringData:\n"
                "      token: plaintext-oops\n"
                "sops:\n"
                "  version: 3.13.1\n",
                "unencrypted data/stringData",
            ),
            (
                "list-item-sops-last-applied.yaml",
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: Secret\n"
                "    metadata:\n"
                "      name: leaked-item-annotation\n"
                "      annotations:\n"
                "        kubectl.kubernetes.io/last-applied-configuration: "
                '\'{"stringData":{"token":"plain"}}\'\n'
                "    stringData:\n"
                "      token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "    sops:\n"
                "      version: 3.13.1\n",
                "last-applied-configuration",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for entry in cases:
                name, content = entry[0], entry[1]
                expected = entry[2] if len(entry) > 2 else name
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(content, encoding="utf-8")
                    result = _run_guardrail(fixture)
                    combined = result.stderr + result.stdout
                    self.assertNotEqual(result.returncode, 0, combined)
                    self.assertIn(name, combined)
                    self.assertIn(expected, combined)

            clean_list = Path(tmp) / "clean-list.yaml"
            clean_list.write_text(
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: ConfigMap\n"
                "    metadata:\n"
                "      name: cm\n",
                encoding="utf-8",
            )
            result = _run_guardrail(clean_list)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            encrypted_list = Path(tmp) / "encrypted-list.enc.yaml"
            encrypted_list.write_text(
                "apiVersion: v1\n"
                "kind: List\n"
                "items:\n"
                "  - apiVersion: v1\n"
                "    kind: Secret\n"
                "    metadata:\n"
                "      name: ok\n"
                "    stringData:\n"
                "      token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
                "sops:\n"
                "  version: 3.13.1\n",
                encoding="utf-8",
            )
            result = _run_guardrail(encrypted_list)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejects_kustomize_secret_generator(self) -> None:
        cases = (
            (
                "kustomization.yaml",
                "apiVersion: kustomize.config.k8s.io/v1beta1\n"
                "kind: Kustomization\n"
                "secretGenerator:\n"
                "  - name: leaked-secret\n"
                "    literals:\n"
                "      - token=super-secret\n",
            ),
            (
                "Kustomization",
                "resources:\n"
                "  - deployment.yaml\n"
                "secretGenerator:\n"
                "  - name: leaked-secret\n"
                "    envs:\n"
                "      - secret.env\n",
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in cases:
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(content, encoding="utf-8")
                    result = _run_guardrail(fixture)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("secretGenerator", result.stderr + result.stdout)

            # Default directory discovery (no file arguments) must also scan capital-K Kustomization
            kustomization = Path(tmp) / "Kustomization"
            result = _run_script(GUARDRAIL_SCRIPT, cwd=Path(tmp))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(kustomization.name, result.stderr + result.stdout)

            for name, content in (
                ("empty-seq.yaml", "kind: Kustomization\nsecretGenerator: []\n"),
                ("null-gen.yaml", "kind: Kustomization\nsecretGenerator: null\n"),
            ):
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(content, encoding="utf-8")
                    result = _run_guardrail(fixture)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            for name, content in (
                ("scalar-gen.yaml", "kind: Kustomization\nsecretGenerator: leaked\n"),
                ("map-gen.yaml", "kind: Kustomization\nsecretGenerator:\n  name: leaked\n"),
            ):
                with self.subTest(case=name):
                    fixture = Path(tmp) / name
                    fixture.write_text(content, encoding="utf-8")
                    result = _run_guardrail(fixture)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("secretGenerator", result.stderr + result.stdout)

    def test_fails_closed_on_malformed_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "broken.yaml"
            broken.write_text(
                "apiVersion: v1\nkind: Secret\ndata: [unterminated\n",
                encoding="utf-8",
            )
            result = _run_guardrail(broken)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("broken.yaml", result.stderr + result.stdout)

    def test_inspects_each_file_in_single_yq_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "valid.enc.yaml"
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
            log_file = root / "yq-calls.log"
            real_yq = shutil.which("yq")
            assert real_yq is not None, "yq must be on PATH"
            stub_bin = root / "bin"
            stub_bin.mkdir()
            stub_yq = stub_bin / "yq"
            stub_yq.write_text(
                "#!/usr/bin/env bash\n"
                f"printf 'call\\n' >> {shlex.quote(str(log_file))}\n"
                f"exec {shlex.quote(real_yq)} \"$@\"\n",
                encoding="utf-8",
            )
            stub_yq.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env['PATH']}"

            result = _run_script(GUARDRAIL_SCRIPT, fixture, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                len(calls),
                1,
                f"expected 1 yq call per file, got {len(calls)}",
            )

    def test_sops_config_scopes_encrypted_regex_to_cluster_secrets(self) -> None:
        sops_cfg = yaml.safe_load((REPO_ROOT / ".sops.yaml").read_text(encoding="utf-8"))
        rules = sops_cfg["creation_rules"]
        self.assertGreaterEqual(len(rules), 2, "expected cluster-secrets rule plus catch-all rule")

        cluster_rule = rules[0]
        self.assertIn("path_regex", cluster_rule)
        self.assertEqual(cluster_rule.get("encrypted_regex"), "^(data|stringData)$")
        cluster_re = re.compile(cluster_rule["path_regex"])
        self.assertIsNotNone(cluster_re.search("clusters/my-cluster/secrets/app.enc.yaml"))
        self.assertIsNotNone(cluster_re.search("clusters/my-cluster/secrets/app.enc.yml"))
        self.assertIsNone(cluster_re.search("clusters/my-cluster/other/values.enc.yaml"))
        self.assertIsNone(cluster_re.search("docs/secret.enc.yaml"))

        catch_all = rules[-1]
        self.assertNotIn(
            "encrypted_regex",
            catch_all,
            "catch-all SOPS rule must encrypt all values, not just data/stringData",
        )
        self.assertNotIn("unencrypted_regex", catch_all)
        self.assertEqual(catch_all.get("age"), cluster_rule.get("age"))
        if "path_regex" in catch_all:
            catch_all_re = re.compile(catch_all["path_regex"])
            self.assertIsNotNone(catch_all_re.search("clusters/my-cluster/other/values.enc.yaml"))
            self.assertIsNotNone(catch_all_re.search("docs/secret.enc.yml"))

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
        ci = _load_ci()
        env = ci["jobs"]["validate"]["env"]
        install_step = _ci_step_run(ci, "validate", "Install validation tools")
        for env_key, pkg in (
            ("YAMLLINT_VERSION", "yamllint"),
            ("KUBERNETES_VALIDATE_VERSION", "kubernetes-validate"),
        ):
            self.assertIn(env_key, env, f"CI validate job must define {env_key}")
            self.assertRegex(str(env[env_key]), r"^\d+\.\d+\.\d+$")
            self.assertIn(f'uv tool install "{pkg}==${{{env_key}}}"', install_step)

    def test_ci_secrets_job_pins_same_yq_version_as_validate_job(self) -> None:
        ci = _load_ci()
        workflow_env = ci.get("env", {})
        validate_env = ci["jobs"]["validate"].get("env", {})
        secrets_env = ci["jobs"]["secrets"].get("env", {})
        validate_yq = validate_env.get("YQ_VERSION") or workflow_env.get("YQ_VERSION")
        secrets_yq = secrets_env.get("YQ_VERSION") or workflow_env.get("YQ_VERSION")
        self.assertRegex(str(validate_yq), r"^v\d+\.\d+\.\d+$")
        self.assertEqual(secrets_yq, validate_yq)
        secrets_steps = ci["jobs"]["secrets"]["steps"]
        step_names = [s["name"] for s in secrets_steps]
        guardrail_idx = step_names.index("Check secret guardrails")
        yq_install_steps = [
            (i, s["run"])
            for i, s in enumerate(secrets_steps)
            if "run" in s and "YQ_VERSION" in s["run"] and "yq_linux_amd64" in s["run"]
        ]
        self.assertTrue(
            yq_install_steps,
            "CI secrets job must install pinned yq before running check-secret-guardrails.sh",
        )
        self.assertLess(
            yq_install_steps[0][0],
            guardrail_idx,
            "CI secrets job must install yq before Check secret guardrails step",
        )

    def test_ci_commit_author_check_fails_closed_on_git_log_error(self) -> None:
        script = _ci_step_run(_load_ci(), "secrets", "Check commit authors")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                **_clean_git_env(),
                "GIT_AUTHOR_NAME": "Real User",
                "GIT_AUTHOR_EMAIL": "real@xinfra.ru",
                "GIT_COMMITTER_NAME": "Real User",
                "GIT_COMMITTER_EMAIL": "real@xinfra.ru",
            }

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

            _git(repo, "init", "-b", "main", env=env)
            (repo / "a.txt").write_text("one\n", encoding="utf-8")
            _git(repo, "add", "a.txt", env=env)
            _git(repo, "commit", "-m", "init", env=env)

            bad_ref_result = run_check("pull_request", base_ref="nonexistent")
            self.assertNotEqual(
                bad_ref_result.returncode,
                0,
                "commit-author check must fail when git log range is invalid",
            )

            (repo / "a.txt").write_text("two\n", encoding="utf-8")
            _git(repo, "add", "a.txt", env=env)
            _git(repo, "commit", "-m", "second", env=env)
            clean_result = run_check("workflow_dispatch")
            self.assertEqual(clean_result.returncode, 0, clean_result.stdout + clean_result.stderr)

            (repo / "a.txt").write_text("three\n", encoding="utf-8")
            _git(repo, "add", "a.txt", env=env)
            _git(
                repo,
                "commit",
                "-m",
                "placeholder",
                env={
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
            log_file = root / "kubeconform.args"
            cache_dir = root / "schema-cache"
            env = _make_kubeconform_stub_env(root, log_file)
            env["KUBECONFORM_CACHE_DIR"] = str(cache_dir)
            manifest = root / "cm.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(
                cache_dir.is_dir(),
                "cache directory must be created before kubeconform runs",
            )
            args = log_file.read_text(encoding="utf-8")
            self.assertIn(f"-cache {cache_dir}", args)

    def test_validate_rendered_falls_back_when_home_and_cache_env_are_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "kubeconform.args"
            tmp_fallback = root / "tmp-fallback"
            tmp_fallback.mkdir()
            env = _make_kubeconform_stub_env(root, log_file)
            for key in ("KUBECONFORM_CACHE_DIR", "XDG_CACHE_HOME", "HOME"):
                env.pop(key, None)
            env["TMPDIR"] = str(tmp_fallback)
            manifest = root / "cm.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            expected_cache = tmp_fallback / ".cache" / "kubeconform"
            self.assertTrue(expected_cache.is_dir())
            args = log_file.read_text(encoding="utf-8")
            self.assertIn(f"-cache {expected_cache}", args)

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

    def test_validate_rendered_fails_on_unknown_kind_without_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            schema_dir = root / "schemas"
            schema_dir.mkdir()
            manifest = root / "mystery.yaml"
            manifest.write_text(
                "apiVersion: example.com/v1\n"
                "kind: MysteryWidget\n"
                "metadata:\n"
                "  name: mystery\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["CRD_SCHEMA_LOCATION"] = (
                f"{schema_dir}/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json"
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("could not find schema", result.stdout + result.stderr)

    def test_validate_rendered_validates_core_kinds_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            schema_dir = root / "schemas"
            schema_dir.mkdir()
            manifest = root / "cm.yaml"
            manifest.write_text(
                "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: demo\ndata:\n  k: v\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["CRD_SCHEMA_LOCATION"] = (
                f"{schema_dir}/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json"
            )
            result = _run_script(VALIDATE_RENDERED_SCRIPT, manifest, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Valid: 1", result.stdout)
            self.assertIn("Skipped: 0", result.stdout)

    def test_validate_rendered_skips_only_explicit_apiextensions_crd_gvk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            schema_dir = root / "schemas"
            schema_dir.mkdir()
            crd = root / "crd.yaml"
            crd.write_text(
                "apiVersion: apiextensions.k8s.io/v1\n"
                "kind: CustomResourceDefinition\n"
                "metadata:\n"
                "  name: widgets.example.com\n"
                "spec:\n"
                "  group: example.com\n"
                "  names:\n"
                "    plural: widgets\n"
                "    kind: Widget\n"
                "  scope: Namespaced\n"
                "  versions:\n"
                "    - name: v1\n"
                "      served: true\n"
                "      storage: true\n"
                "      schema:\n"
                "        openAPIV3Schema:\n"
                "          type: object\n",
                encoding="utf-8",
            )
            fake_crd = root / "fake-crd.yaml"
            fake_crd.write_text(
                "apiVersion: example.com/v1\n"
                "kind: CustomResourceDefinition\n"
                "metadata:\n"
                "  name: fake\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["CRD_SCHEMA_LOCATION"] = (
                f"{schema_dir}/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json"
            )
            valid_result = _run_script(VALIDATE_RENDERED_SCRIPT, crd, env=env)
            self.assertEqual(
                valid_result.returncode, 0, valid_result.stdout + valid_result.stderr
            )
            self.assertIn("Skipped: 1", valid_result.stdout)

            fake_result = _run_script(VALIDATE_RENDERED_SCRIPT, fake_crd, env=env)
            self.assertNotEqual(
                fake_result.returncode, 0, fake_result.stdout + fake_result.stderr
            )
            self.assertIn("could not find schema", fake_result.stdout + fake_result.stderr)

    def test_validate_kubernetes_batches_yq_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifests_dir = root / "clusters/demo"
            manifests_dir.mkdir(parents=True)
            files = []
            for idx in range(3):
                path = manifests_dir / f"cm-{idx}.yaml"
                path.write_text(
                    f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm-{idx}\n",
                    encoding="utf-8",
                )
                files.append(path)

            log_file = root / "yq-calls.log"
            stub_bin = root / "bin"
            stub_bin.mkdir()
            _write_counting_yq_stub(stub_bin, log_file)
            stub_kc = stub_bin / "kubeconform"
            stub_kc.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            stub_kc.chmod(0o755)
            env = os.environ.copy()
            env["PATH"] = f"{stub_bin}:{env['PATH']}"

            result = _run_script(VALIDATE_KUBERNETES_SCRIPT, *files, cwd=root, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                len(calls),
                1,
                f"expected 1 batched yq call for {len(files)} files, got {len(calls)}",
            )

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

    def test_validate_kustomize_skips_component_and_builds_referencing_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            component = root / "clusters/patches/defaults"
            component.mkdir(parents=True)
            (component / "patch.yaml").write_text(
                "apiVersion: v1\n"
                "kind: ConfigMap\n"
                "metadata:\n"
                "  name: not-used\n"
                "  labels:\n"
                "    managed-by: shared-component\n",
                encoding="utf-8",
            )
            (component / "kustomization.yaml").write_text(
                "apiVersion: kustomize.config.k8s.io/v1alpha1\n"
                "kind: Component\n"
                "patches:\n"
                "  - path: patch.yaml\n"
                "    target:\n"
                "      kind: ConfigMap\n",
                encoding="utf-8",
            )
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
                "  - cm.yaml\n"
                "components:\n"
                "  - ../patches/defaults\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_KUSTOMIZE_SCRIPT, cwd=root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("kustomize build clusters/patches/defaults", result.stdout)
            self.assertIn("kustomize build clusters/demo", result.stdout)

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
                _flux_kustomization_yaml("empty-path-stage", ""),
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("empty spec.path", result.stderr)

    def test_validate_flux_fails_on_unnamed_empty_spec_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stages_dir = root / "clusters/demo/kustomizations"
            stages_dir.mkdir(parents=True)
            (stages_dir / "stages.yaml").write_text(
                "apiVersion: kustomize.toolkit.fluxcd.io/v1\n"
                "kind: Kustomization\n",
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("empty spec.path", result.stderr)

    def test_validate_flux_batches_yq_and_dedupes_identical_overlays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_file = root / "kubeconform.calls"
            yq_log = root / "yq.calls"
            env = _make_kubeconform_stub_env(root, log_file)
            _write_counting_yq_stub(root / "bin", yq_log)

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
            (stages_dir / "stage-a.yaml").write_text(
                _flux_kustomization_yaml("infra-a", "./clusters/demo/infra"),
                encoding="utf-8",
            )
            (stages_dir / "stage-b.yaml").write_text(
                _flux_kustomization_yaml("infra-b", "clusters/demo/infra"),
                encoding="utf-8",
            )
            result = _run_script(VALIDATE_FLUX_SCRIPT, cwd=root, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            yq_calls = yq_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                len(yq_calls),
                1,
                f"expected 1 batched yq call, got {len(yq_calls)}",
            )
            kc_calls = log_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                len(kc_calls),
                1,
                f"expected 1 kubeconform call for duplicate overlay, got {len(kc_calls)}",
            )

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
            log_file = root / "kubeconform.calls"
            env = _make_kubeconform_stub_env(root, log_file)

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
                _flux_kustomization_yaml("infra", "./clusters/demo/infra"),
                encoding="utf-8",
            )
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

        self.assertTrue(
            matches("secret-guardrails", "clusters/my-cluster/Kustomization"),
            "secret-guardrails should trigger on capital-K Kustomization files",
        )
        self.assertTrue(
            matches("secret-guardrails", "clusters/my-cluster/secrets/app.enc.yaml"),
            "secret-guardrails should trigger on encrypted secret manifests",
        )

        for path in (
            "clusters/my-cluster/infrastructure/cilium/helm.yaml",
            "clusters/my-cluster/releases/apps/app.yml",
            "clusters/my-cluster/Kustomization",
            "clusters/my-cluster/secrets/app.enc.yaml",
            ".github/workflows/ci.yaml",
            ".sops.yaml",
            "devenv.nix",
        ):
            self.assertTrue(
                matches("python-utils", path),
                f"python-utils should trigger on {path}",
            )


class TruffleHogPrePushTests(unittest.TestCase):
    def _init_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "-b", "main")
        _git(path, "config", "user.name", "Test User")
        _git(path, "config", "user.email", "test@example.com")

    def _run_trufflehog_stub(
        self,
        root: Path,
        repo: Path,
        extra_env: dict[str, str] | None = None,
    ) -> list[str]:
        args_file = root / "trufflehog-args.txt"
        stub = root / "fake-trufflehog.sh"
        stub.write_text(
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {shlex.quote(str(args_file))}\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        env = _clean_git_env()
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
            _git(origin, "init", "--bare", "-b", "main")

            repo = root / "repo"
            self._init_repo(repo)
            _git(repo, "remote", "add", "origin", str(origin))

            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")
            base_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "-u", "origin", "main")

            (repo / "file.txt").write_text("commit 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: second")

            (repo / "file.txt").write_text("commit 3\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: third")

            self.assertEqual(
                self._run_trufflehog_stub(root, repo),
                ["git", "file://.", "--since-commit", base_sha, "--fail"],
            )

    def test_prefers_valid_non_zero_pre_commit_from_ref_over_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            origin.mkdir()
            _git(origin, "init", "--bare", "-b", "main")

            repo = root / "repo"
            self._init_repo(repo)
            _git(repo, "remote", "add", "origin", str(origin))

            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")
            _git(repo, "push", "-u", "origin", "main")

            (repo / "file.txt").write_text("second\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: second")
            second_sha = _git(repo, "rev-parse", "HEAD")

            (repo / "file.txt").write_text("third\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: third")

            self.assertEqual(
                self._run_trufflehog_stub(
                    root,
                    repo,
                    extra_env={"PRE_COMMIT_FROM_REF": second_sha},
                ),
                ["git", "file://.", "--since-commit", second_sha, "--fail"],
            )

    def test_scans_all_commits_on_new_branch_without_upstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            origin.mkdir()
            _git(origin, "init", "--bare", "-b", "main")

            repo = root / "repo"
            self._init_repo(repo)
            _git(repo, "remote", "add", "origin", str(origin))

            (repo / "file.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: base")
            base_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "push", "-u", "origin", "main")

            _git(repo, "checkout", "-b", "feat/new-branch")
            (repo / "file.txt").write_text("branch commit 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: first on branch")
            first_branch_sha = _git(repo, "rev-parse", "HEAD")

            (repo / "file.txt").write_text("branch commit 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: second on branch")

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
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: first")
            first_sha = _git(repo, "rev-parse", "HEAD")

            (repo / "file.txt").write_text("second\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: second")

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
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "chore: initial")

            self.assertEqual(
                self._run_trufflehog_stub(root, repo),
                ["git", "file://.", "--fail"],
            )


if __name__ == "__main__":
    unittest.main()
