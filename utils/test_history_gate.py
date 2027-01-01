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


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def _init_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _run_gate(
    repo: Path,
    *,
    config: dict[str, object] | None = None,
    skip_trufflehog: bool = True,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(GATE_SCRIPT), "--repo", str(repo)]
    if skip_trufflehog:
        cmd.append("--skip-trufflehog")
    if config is not None:
        cfg_path = repo.parent / "gate-config.json"
        cfg_path.write_text(json.dumps(config), encoding="utf-8")
        cmd.extend(["--config", str(cfg_path)])
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


class HistoryGateTests(unittest.TestCase):
    def test_accepts_clean_repository_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            (repo / "secret.enc.yaml").write_text(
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
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: add encrypted secret")

            res = _run_gate(repo)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_rejects_historical_unencrypted_last_applied_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            secret_file = repo / "secret.enc.yaml"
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
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: add secret with leak")

            # Even if fixed in HEAD, history must still fail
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
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "fix: remove annotation in head")

            res = _run_gate(repo)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("last-applied-configuration", res.stdout + res.stderr)

    def test_rejects_historical_plaintext_secret_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            secret_file = repo / "leaked-secret.yaml"
            secret_file.write_text(
                "apiVersion: v1\n"
                "kind: Secret\n"
                "metadata:\n"
                "  name: leaked\n"
                "stringData:\n"
                "  token: plaintext-token\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: accidentally commit plaintext secret")

            secret_file.unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "fix: delete secret")

            res = _run_gate(repo)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("plaintext-secret", res.stdout + res.stderr)

    def test_rejects_forbidden_author_email_in_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            _git(repo, "config", "user.email", "personal.user@example.org")
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "docs: initial")

            res = _run_gate(
                repo,
                config={"forbidden_emails": ["personal.user@example.org"]},
            )
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("forbidden-email", res.stdout + res.stderr)

    def test_rejects_forbidden_literals_and_regexes_in_blobs_and_commit_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            (repo / "config.yaml").write_text("endpoint: 198.51.100.42\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "feat: wire secret-vpn-workload")

            res = _run_gate(
                repo,
                config={
                    "forbidden_literals": ["198.51.100.42"],
                    "forbidden_regexes": [r"\bsecret-vpn-workload\b"],
                },
            )
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            combined = res.stdout + res.stderr
            self.assertIn("forbidden-content", combined)
            self.assertIn("forbidden-commit-message", combined)
            # Must not echo raw literal secret in output
            self.assertNotIn("198.51.100.42", combined)

    def test_rejects_forbidden_path_glob_even_after_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_repo(repo)
            draft = repo / "docs" / "superpowers" / "plans" / "draft.md"
            draft.parent.mkdir(parents=True)
            draft.write_text("internal notes\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "docs: add draft")

            draft.unlink()
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "chore: remove draft")

            res = _run_gate(
                repo,
                config={"forbidden_path_globs": ["docs/superpowers/*"]},
            )
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("forbidden-path", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
