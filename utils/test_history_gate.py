#!/usr/bin/env python3
"""Black-box CLI tests for the Pre-Publish History Gate."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import check_history_gate
from manifest_test_helpers import REPO_ROOT, clean_git_env, run_git

GATE_SCRIPT = REPO_ROOT / "utils" / "check_history_gate.py"


def _run_gate(
    repo: Path,
    *,
    config: dict[str, object] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(GATE_SCRIPT), "--repo", str(repo), "--skip-trufflehog"]
    if config is not None:
        cfg_path = repo.parent / "gate-config.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        cmd.extend(["--config", str(cfg_path)])
    return subprocess.run(cmd, capture_output=True, text=True, check=False, env=clean_git_env())


def _scan(
    repo: Path,
    *,
    config: check_history_gate.GateConfig | None = None,
) -> list[check_history_gate.Finding]:
    return check_history_gate.scan_repository(
        repo,
        config if config is not None else check_history_gate.GateConfig(),
        skip_trufflehog=True,
    )


def _format_findings(findings: list[check_history_gate.Finding]) -> str:
    return "\n".join(f"[{f.category}] {f.location}: {f.detail}" for f in findings)


class HistoryGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        run_git(self.repo, "init", "-b", "main")
        run_git(self.repo, "config", "user.name", "Test User")
        run_git(self.repo, "config", "user.email", "test@example.com")

    def test_accepts_clean_repository_history(self) -> None:
        (self.repo / "secret.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: app\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add encrypted secret")

        res = _run_gate(self.repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_fails_closed_on_malformed_yaml_declaring_kind_secret(self) -> None:
        (self.repo / "broken-secret.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: broken\n"
            "stringData:\n"
            "  token: [unterminated\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: commit malformed secret yaml")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("broken-secret.yaml", combined)

    def test_ignores_malformed_yaml_without_kind_secret(self) -> None:
        (self.repo / "broken-non-secret.yaml").write_text(
            "apiVersion: external-secrets.io/v1beta1\n"
            "kind: SecretStore\n"
            "metadata:\n"
            "  name: broken\n"
            "spec: [unterminated\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: commit malformed non-secret yaml")

        self.assertEqual(_scan(self.repo), [])

    def test_ignores_top_level_templates_yaml_paths(self) -> None:
        tpl_secret = self.repo / "templates" / "secret.yaml"
        tpl_secret.parent.mkdir(parents=True)
        tpl_secret.write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: {{ include \"chart.fullname\" . }}\n"
            "stringData:\n"
            "  token: {{ .Values.token }}\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add top-level helm template secret")

        self.assertEqual(_scan(self.repo), [])

    def test_rejects_sops_secret_with_unencrypted_data_or_string_data(self) -> None:
        (self.repo / "partial-stringdata.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: partial-stringdata\n"
            "stringData:\n"
            "  encrypted: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "  leaked: plaintext-value\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        (self.repo / "partial-data.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: partial-data\n"
            "data:\n"
            "  leaked: cGxhaW50ZXh0\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add partially unencrypted sops secrets")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("partial-stringdata.enc.yaml", combined)
        self.assertIn("partial-data.enc.yaml", combined)

    def test_accepts_sops_secret_with_empty_or_null_data_entries(self) -> None:
        (self.repo / "empty-values.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: empty-values\n"
            "data:\n"
            "  empty_str: ''\n"
            "  null_val: null\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add sops secret with empty and null values")

        self.assertEqual(_scan(self.repo), [])

    def test_rejects_sops_secret_with_non_mapping_data_section(self) -> None:
        (self.repo / "non-mapping-data.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: non-mapping-data\n"
            "data:\n"
            "  - plaintext-list-entry\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add sops secret with list data")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("non-mapping-data.enc.yaml", combined)

    def test_rejects_historical_unencrypted_last_applied_configuration(self) -> None:
        secret_file = self.repo / "secret.enc.yaml"
        secret_file.write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: leaked\n"
            "  annotations:\n"
            "    kubectl.kubernetes.io/last-applied-configuration: '{\"data\":{\"k\":\"v\"}}'\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add secret with leak")

        secret_file.write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: leaked\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "fix: remove annotation in head")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("last-applied-configuration", combined)

    def test_accepts_multiline_sops_encrypted_last_applied_configuration(self) -> None:
        (self.repo / "multiline-encrypted.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: valid-multiline\n"
            "  annotations:\n"
            "    kubectl.kubernetes.io/last-applied-configuration: |\n"
            "      ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(
            self.repo,
            "commit",
            "-m",
            "feat: add multiline encrypted last-applied-configuration",
        )

        self.assertEqual(_scan(self.repo), [])

    def test_rejects_partially_encrypted_last_applied_configuration(self) -> None:
        (self.repo / "partial-embedded.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: partial-embedded\n"
            "  annotations:\n"
            "    kubectl.kubernetes.io/last-applied-configuration: "
            '\'{"secret":"plain","x":"ENC[AES256_GCM,data:a,iv:b,tag:c,type:str]"}\'\n'
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        (self.repo / "partial-concat.enc.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: partial-concat\n"
            "  annotations:\n"
            "    kubectl.kubernetes.io/last-applied-configuration: |\n"
            "      ENC[AES256_GCM,data:a,iv:b,tag:c,type:str]\n"
            "      plaintext-leak\n"
            "stringData:\n"
            "  token: ENC[AES256_GCM,data:abc,iv:def,tag:ghi,type:str]\n"
            "sops:\n"
            "  version: 3.13.1\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(
            self.repo,
            "commit",
            "-m",
            "feat: add partially encrypted last-applied-configuration",
        )

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("partial-embedded.enc.yaml", combined)
        self.assertIn("partial-concat.enc.yaml", combined)

    def test_rejects_historical_plaintext_secret_even_with_braces(self) -> None:
        secret_file = self.repo / "leaked-secret.yaml"
        secret_file.write_text(
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: leaked\n"
            "stringData:\n"
            "  token: '{{plaintext-token}}'\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: accidentally commit plaintext secret")

        secret_file.unlink()
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-m", "fix: delete secret")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("plaintext-secret", combined)

    def test_rejects_forbidden_author_email_in_history(self) -> None:
        run_git(self.repo, "config", "user.email", "personal.user@example.org")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "docs: initial")

        config = check_history_gate.GateConfig(
            forbidden_emails=frozenset({"personal.user@example.org"})
        )
        findings = _scan(self.repo, config=config)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("forbidden-email", combined)

    def test_rejects_forbidden_literals_and_regexes_in_blobs_and_commit_messages(self) -> None:
        import re

        (self.repo / "config.yaml").write_text("endpoint: 198.51.100.42\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: wire secret-vpn-workload")

        config = check_history_gate.GateConfig(
            forbidden_literals=("198.51.100.42",),
            forbidden_regexes=(re.compile(r"\bsecret-vpn-workload\b", re.IGNORECASE),),
        )
        findings = _scan(self.repo, config=config)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("forbidden-content", combined)
        self.assertIn("forbidden-commit-message", combined)
        self.assertNotIn("198.51.100.42", combined)

    def test_rejects_forbidden_path_even_when_blob_matches_clean_file(self) -> None:
        (self.repo / "clean.md").write_text("identical content\n", encoding="utf-8")
        draft = self.repo / "docs" / "superpowers" / "plans" / "draft.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("identical content\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "docs: add draft")

        draft.unlink()
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-m", "chore: remove draft")

        config = check_history_gate.GateConfig(forbidden_path_globs=("docs/superpowers/*",))
        findings = _scan(self.repo, config=config)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("forbidden-path", combined)

    def test_rejects_non_ascii_forbidden_path(self) -> None:
        non_ascii = self.repo / "docs" / "секрет" / "план.md"
        non_ascii.parent.mkdir(parents=True)
        non_ascii.write_text("draft\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "docs: add non-ascii path")

        config = check_history_gate.GateConfig(forbidden_path_globs=("docs/секрет/*",))
        findings = _scan(self.repo, config=config)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("forbidden-path", combined)
        self.assertIn("docs/секрет/план.md", combined)

    def test_rejects_forbidden_path_introduced_in_merge_commit(self) -> None:
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "chore: base")

        run_git(self.repo, "checkout", "-b", "feature")
        (self.repo / "feature.txt").write_text("feature\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: branch commit")

        run_git(self.repo, "checkout", "main")
        (self.repo / "main.txt").write_text("main\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "chore: main commit")

        run_git(self.repo, "merge", "--no-ff", "--no-commit", "feature")
        evil = self.repo / "docs" / "superpowers" / "evil-merge.md"
        evil.parent.mkdir(parents=True)
        evil.write_text("introduced during merge\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "merge: introduce forbidden path in merge commit")

        config = check_history_gate.GateConfig(forbidden_path_globs=("docs/superpowers/*",))
        findings = _scan(self.repo, config=config)
        combined = _format_findings(findings)
        self.assertTrue(findings, combined)
        self.assertIn("forbidden-path", combined)
        self.assertIn("docs/superpowers/evil-merge.md", combined)

    def test_scans_all_repeated_repo_flags(self) -> None:
        (self.repo / "leaked.yaml").write_text(
            "apiVersion: v1\nkind: Secret\nmetadata:\n  name: bad\nstringData:\n  k: v\n",
            encoding="utf-8",
        )
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: leak")

        clean_repo = Path(self._tmp.name) / "clean-repo"
        clean_repo.mkdir()
        run_git(clean_repo, "init", "-b", "main")
        run_git(clean_repo, "config", "user.name", "Test User")
        run_git(clean_repo, "config", "user.email", "test@example.com")
        (clean_repo / "README.md").write_text("ok\n", encoding="utf-8")
        run_git(clean_repo, "add", ".")
        run_git(clean_repo, "commit", "-m", "docs: clean")

        res = subprocess.run(
            [
                sys.executable,
                str(GATE_SCRIPT),
                "--repo",
                str(self.repo),
                "--repo",
                str(clean_repo),
                "--skip-trufflehog",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=clean_git_env(),
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"FAIL: 1 history gate finding(s) in {self.repo}", res.stderr)
        self.assertIn(f"PASS: 0 history gate findings in {clean_repo}", res.stdout)

    def test_scans_blobs_with_single_batched_cat_file_process(self) -> None:
        (self.repo / "clean.yaml").write_text("apiVersion: v1\nkind: ConfigMap\n", encoding="utf-8")
        (self.repo / "empty.txt").write_text("", encoding="utf-8")
        (self.repo / "image.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00payload")
        secret_file = self.repo / "historical-secret.yaml"
        secret_file.write_text(
            "apiVersion: v1\nkind: Secret\nmetadata:\n  name: hist\nstringData:\n  k: v\n",
            encoding="utf-8",
        )
        (self.repo / "notes.txt").write_text("endpoint: 198.51.100.99\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add mixed blobs")

        secret_file.unlink()
        run_git(self.repo, "add", "-A")
        run_git(self.repo, "commit", "-m", "fix: remove secret")

        config = check_history_gate.GateConfig(forbidden_literals=("198.51.100.99",))
        with (
            patch.object(
                check_history_gate.subprocess, "run", wraps=subprocess.run
            ) as mock_run,
            patch.object(
                check_history_gate.subprocess, "Popen", wraps=subprocess.Popen
            ) as mock_popen,
        ):
            findings = check_history_gate.scan_repository(
                self.repo,
                config,
                skip_trufflehog=True,
            )

        categories = {f.category for f in findings}
        self.assertIn("plaintext-secret", categories)
        self.assertIn("forbidden-content", categories)

        per_blob_calls = [
            call.args[0]
            for call in mock_run.call_args_list
            if call.args and "cat-file" in call.args[0] and "blob" in call.args[0]
        ]
        self.assertEqual(
            per_blob_calls,
            [],
            f"unexpected per-blob cat-file calls: {per_blob_calls}",
        )

        batch_calls = [
            call.args[0]
            for call in mock_popen.call_args_list
            if call.args and "cat-file" in call.args[0] and "--batch" in call.args[0]
        ]
        self.assertEqual(
            len(batch_calls),
            1,
            f"expected 1 batched cat-file call, got {batch_calls}",
        )

    def test_handles_empty_commit_without_blobs(self) -> None:
        run_git(self.repo, "commit", "--allow-empty", "-m", "chore: empty")
        findings = check_history_gate.scan_repository(
            self.repo,
            check_history_gate.GateConfig(),
            skip_trufflehog=True,
        )
        self.assertEqual(findings, [])

    def _scan_with_trufflehog_stub(self, stub_body: str) -> list[check_history_gate.Finding]:
        stub_bin = Path(self._tmp.name) / "stub-bin"
        stub_bin.mkdir(exist_ok=True)
        stub = stub_bin / "trufflehog"
        stub.write_text(f"#!/usr/bin/env bash\n{stub_body}\n", encoding="utf-8")
        stub.chmod(0o755)
        env_path = f"{stub_bin}:{os.environ.get('PATH', '')}"
        with patch.dict(os.environ, {"PATH": env_path}):
            return check_history_gate.scan_repository(
                self.repo,
                check_history_gate.GateConfig(),
            )

    def _commit_clean_readme(self) -> None:
        (self.repo / "README.md").write_text("clean\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "docs: clean")

    def test_trufflehog_clean_exit_passes_gate(self) -> None:
        self._commit_clean_readme()

        self.assertEqual(self._scan_with_trufflehog_stub("exit 0"), [])

    def test_missing_trufflehog_reports_clean_finding(self) -> None:
        self._commit_clean_readme()

        with patch.object(check_history_gate.subprocess, "run", side_effect=FileNotFoundError):
            findings = check_history_gate._check_trufflehog(self.repo)

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, "trufflehog")
        self.assertIn("not found", findings[0].detail.lower())

    def test_trufflehog_parses_json_findings_and_ignores_noise(self) -> None:
        self._commit_clean_readme()

        finding_full = json.dumps(
            {
                "DetectorName": "GitHub",
                "Verified": True,
                "SourceMetadata": {
                    "Data": {
                        "Git": {
                            "commit": "0123456789abcdef0123456789abcdef01234567",
                            "file": "clusters/leaked.yaml",
                        }
                    }
                },
            }
        )
        finding_minimal = json.dumps(
            {
                "DetectorName": "Generic",
                "SourceMetadata": "unexpected-shape",
            }
        )
        info_line = json.dumps({"level": "info", "msg": "finished scanning"})
        stub_body = (
            "cat <<'EOF'\n"
            "\n"
            "not-valid-json\n"
            f"{info_line}\n"
            f"{finding_full}\n"
            f"{finding_minimal}\n"
            "EOF\n"
            "exit 183"
        )
        findings = self._scan_with_trufflehog_stub(stub_body)
        combined = _format_findings(findings)
        self.assertEqual(len(findings), 2, combined)
        self.assertIn(
            "[trufflehog] commit:0123456789 (clusters/leaked.yaml): Detector=GitHub verified=True",
            combined,
        )
        self.assertIn(
            "[trufflehog] commit: (): Detector=Generic verified=False",
            combined,
        )

    def test_rejects_plaintext_secret_duplicated_under_templates_path(self) -> None:
        plaintext_secret = (
            "apiVersion: v1\n"
            "kind: Secret\n"
            "metadata:\n"
            "  name: dup-leak\n"
            "stringData:\n"
            "  token: leaked\n"
        )
        # Commit under clusters/ first, then add the exact same blob under templates/ in a
        # newer commit so rev-list --objects --all attributes the shared SHA to templates/.
        (self.repo / "clusters").mkdir()
        (self.repo / "clusters" / "z-secret.yaml").write_text(plaintext_secret, encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add cluster secret blob")
        (self.repo / "templates").mkdir()
        (self.repo / "templates" / "a-secret.yaml").write_text(plaintext_secret, encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: duplicate secret blob under templates")

        findings = _scan(self.repo)
        combined = _format_findings(findings)
        self.assertTrue(
            any(f.category == "plaintext-secret" for f in findings),
            f"expected plaintext-secret finding for duplicated blob, got:\n{combined}",
        )

    def test_loads_json_config_via_cli(self) -> None:
        (self.repo / "app.yaml").write_text("host: internal.example.test\n", encoding="utf-8")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-m", "feat: add forbidden literal")

        res = _run_gate(
            self.repo,
            config={
                "forbidden_emails": ["blocked@example.org"],
                "forbidden_path_globs": ["secrets/*"],
                "forbidden_literals": ["INTERNAL.EXAMPLE.TEST"],
                "forbidden_regexes": [r"host:\s+\w+\.example\.test"],
            },
        )
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("[forbidden-content]", res.stderr)

    def test_trufflehog_uses_file_uri_for_paths_with_spaces(self) -> None:
        spaced_repo = Path(self._tmp.name) / "repo with spaces"
        spaced_repo.mkdir()
        run_git(spaced_repo, "init", "-b", "main")
        run_git(spaced_repo, "config", "user.name", "Test User")
        run_git(spaced_repo, "config", "user.email", "test@example.com")
        (spaced_repo / "README.md").write_text("clean\n", encoding="utf-8")
        run_git(spaced_repo, "add", ".")
        run_git(spaced_repo, "commit", "-m", "docs: clean")

        captured: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(check_history_gate.subprocess, "run", side_effect=fake_run):
            findings = check_history_gate._check_trufflehog(spaced_repo)

        self.assertEqual(findings, [])
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][2], spaced_repo.resolve().as_uri())

    def test_trufflehog_nonzero_without_json_findings_fails_closed(self) -> None:
        self._commit_clean_readme()

        stub_body = (
            "echo 'fatal: unable to open git repo' >&2\n"
            "exit 2"
        )
        findings = self._scan_with_trufflehog_stub(stub_body)
        combined = _format_findings(findings)
        self.assertEqual(len(findings), 1, combined)
        self.assertIn("[trufflehog]", combined)
        self.assertIn(str(self.repo.resolve()), combined)
        self.assertIn("trufflehog exited with code 2: fatal: unable to open git repo", combined)


if __name__ == "__main__":
    unittest.main()
