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
from manifest_test_helpers import REPO_ROOT

GATE_SCRIPT = REPO_ROOT / "utils" / "check_history_gate.py"


def _clean_git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=_clean_git_env(),
    )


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
    return subprocess.run(cmd, capture_output=True, text=True, check=False, env=_clean_git_env())


class HistoryGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.com")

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add encrypted secret")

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: commit malformed secret yaml")

        res = _run_gate(self.repo)
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: commit malformed non-secret yaml")

        res = _run_gate(self.repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add partially unencrypted sops secrets")

        res = _run_gate(self.repo)
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add sops secret with empty and null values")

        res = _run_gate(self.repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add sops secret with list data")

        res = _run_gate(self.repo)
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add secret with leak")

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "fix: remove annotation in head")

        res = _run_gate(self.repo)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("last-applied-configuration", res.stdout + res.stderr)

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add multiline encrypted last-applied-configuration")

        res = _run_gate(self.repo)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add partially encrypted last-applied-configuration")

        res = _run_gate(self.repo)
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: accidentally commit plaintext secret")

        secret_file.unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "fix: delete secret")

        res = _run_gate(self.repo)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("plaintext-secret", res.stdout + res.stderr)

    def test_rejects_forbidden_author_email_in_history(self) -> None:
        _git(self.repo, "config", "user.email", "personal.user@example.org")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: initial")

        res = _run_gate(
            self.repo,
            config={"forbidden_emails": ["personal.user@example.org"]},
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("forbidden-email", res.stdout + res.stderr)

    def test_rejects_forbidden_literals_and_regexes_in_blobs_and_commit_messages(self) -> None:
        (self.repo / "config.yaml").write_text("endpoint: 198.51.100.42\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: wire secret-vpn-workload")

        res = _run_gate(
            self.repo,
            config={
                "forbidden_literals": ["198.51.100.42"],
                "forbidden_regexes": [r"\bsecret-vpn-workload\b"],
            },
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("forbidden-content", combined)
        self.assertIn("forbidden-commit-message", combined)
        self.assertNotIn("198.51.100.42", combined)

    def test_rejects_forbidden_path_even_when_blob_matches_clean_file(self) -> None:
        (self.repo / "clean.md").write_text("identical content\n", encoding="utf-8")
        draft = self.repo / "docs" / "superpowers" / "plans" / "draft.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("identical content\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: add draft")

        draft.unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "chore: remove draft")

        res = _run_gate(
            self.repo,
            config={"forbidden_path_globs": ["docs/superpowers/*"]},
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("forbidden-path", res.stdout + res.stderr)

    def test_rejects_non_ascii_forbidden_path(self) -> None:
        non_ascii = self.repo / "docs" / "секрет" / "план.md"
        non_ascii.parent.mkdir(parents=True)
        non_ascii.write_text("draft\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: add non-ascii path")

        res = _run_gate(
            self.repo,
            config={"forbidden_path_globs": ["docs/секрет/*"]},
        )
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("forbidden-path", combined)
        self.assertIn("docs/секрет/план.md", combined)

    def test_rejects_forbidden_path_introduced_in_merge_commit(self) -> None:
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: base")

        _git(self.repo, "checkout", "-b", "feature")
        (self.repo / "feature.txt").write_text("feature\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: branch commit")

        _git(self.repo, "checkout", "main")
        (self.repo / "main.txt").write_text("main\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "chore: main commit")

        _git(self.repo, "merge", "--no-ff", "--no-commit", "feature")
        evil = self.repo / "docs" / "superpowers" / "evil-merge.md"
        evil.parent.mkdir(parents=True)
        evil.write_text("introduced during merge\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "merge: introduce forbidden path in merge commit")

        res = _run_gate(
            self.repo,
            config={"forbidden_path_globs": ["docs/superpowers/*"]},
        )
        combined = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("forbidden-path", combined)
        self.assertIn("docs/superpowers/evil-merge.md", combined)

    def test_scans_all_repeated_repo_flags(self) -> None:
        (self.repo / "leaked.yaml").write_text(
            "apiVersion: v1\nkind: Secret\nmetadata:\n  name: bad\nstringData:\n  k: v\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: leak")

        clean_repo = Path(self._tmp.name) / "clean-repo"
        clean_repo.mkdir()
        _git(clean_repo, "init", "-b", "main")
        _git(clean_repo, "config", "user.name", "Test User")
        _git(clean_repo, "config", "user.email", "test@example.com")
        (clean_repo / "README.md").write_text("ok\n", encoding="utf-8")
        _git(clean_repo, "add", ".")
        _git(clean_repo, "commit", "-m", "docs: clean")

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
            env=_clean_git_env(),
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
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "feat: add mixed blobs")

        secret_file.unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "fix: remove secret")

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
        _git(self.repo, "commit", "--allow-empty", "-m", "chore: empty")
        findings = check_history_gate.scan_repository(
            self.repo,
            check_history_gate.GateConfig(),
            skip_trufflehog=True,
        )
        self.assertEqual(findings, [])

    def _run_gate_with_trufflehog_stub(self, stub_body: str) -> subprocess.CompletedProcess[str]:
        stub_bin = Path(self._tmp.name) / "stub-bin"
        stub_bin.mkdir(exist_ok=True)
        stub = stub_bin / "trufflehog"
        stub.write_text(f"#!/usr/bin/env bash\n{stub_body}\n", encoding="utf-8")
        stub.chmod(0o755)
        env = _clean_git_env()
        env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
        return subprocess.run(
            [sys.executable, str(GATE_SCRIPT), "--repo", str(self.repo)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def test_trufflehog_clean_exit_passes_gate(self) -> None:
        (self.repo / "README.md").write_text("clean\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: clean")

        res = self._run_gate_with_trufflehog_stub("exit 0")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PASS: 0 history gate findings", res.stdout)

    def test_trufflehog_parses_json_findings_and_ignores_noise(self) -> None:
        (self.repo / "README.md").write_text("clean\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: clean")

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
        res = self._run_gate_with_trufflehog_stub(stub_body)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(
            "[trufflehog] commit:0123456789 (clusters/leaked.yaml): Detector=GitHub verified=True",
            res.stderr,
        )
        self.assertIn(
            "[trufflehog] commit: (): Detector=Generic verified=False",
            res.stderr,
        )
        self.assertIn("FAIL: 2 history gate finding(s)", res.stderr)

    def test_trufflehog_nonzero_without_json_findings_fails_closed(self) -> None:
        (self.repo / "README.md").write_text("clean\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "docs: clean")

        stub_body = (
            "echo 'fatal: unable to open git repo' >&2\n"
            "exit 2"
        )
        res = self._run_gate_with_trufflehog_stub(stub_body)
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[trufflehog]", res.stderr)
        self.assertIn(str(self.repo.resolve()), res.stderr)
        self.assertIn("trufflehog exited with code 2: fatal: unable to open git repo", res.stderr)
        self.assertIn("FAIL: 1 history gate finding(s)", res.stderr)


if __name__ == "__main__":
    unittest.main()
