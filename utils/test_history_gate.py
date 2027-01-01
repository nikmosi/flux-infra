#!/usr/bin/env python3
"""Black-box CLI tests for the Pre-Publish History Gate."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GATE_SCRIPT = REPO_ROOT / "utils" / "check_history_gate.py"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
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
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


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
        )
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(f"FAIL: 1 history gate finding(s) in {self.repo}", res.stderr)
        self.assertIn(f"PASS: 0 history gate findings in {clean_repo}", res.stdout)


if __name__ == "__main__":
    unittest.main()
