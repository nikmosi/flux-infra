#!/usr/bin/env python3
"""Pre-Publish History Gate: exhaustive black-box scanner across full Git history."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class GateConfig:
    forbidden_emails: list[str] = field(default_factory=list)
    forbidden_path_globs: list[str] = field(default_factory=list)
    forbidden_literals: list[str] = field(default_factory=list)
    forbidden_regexes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Finding:
    category: str
    location: str
    detail: str


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _load_config(path: Path | None) -> GateConfig:
    if path is None:
        return GateConfig()
    raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return GateConfig(
        forbidden_emails=[str(x).lower() for x in raw.get("forbidden_emails", [])],
        forbidden_path_globs=[str(x) for x in raw.get("forbidden_path_globs", [])],
        forbidden_literals=[str(x) for x in raw.get("forbidden_literals", [])],
        forbidden_regexes=[str(x) for x in raw.get("forbidden_regexes", [])],
    )


def _check_yaml_blob(sha: str, paths: list[str], text: str) -> list[Finding]:
    findings: list[Finding] = []
    yaml_paths = [p for p in paths if p.endswith((".yaml", ".yml")) and "/templates/" not in p]
    if not yaml_paths:
        return findings

    is_sops_file = any(p.endswith((".enc.yaml", ".enc.yml")) for p in yaml_paths) or bool(
        re.search(r"^sops:\s*$", text, re.MULTILINE)
    )
    if is_sops_file and "last-applied-configuration" in text:
        for line in text.splitlines():
            if "last-applied-configuration" in line and "ENC[" not in line:
                findings.append(
                    Finding(
                        category="unencrypted-last-applied-configuration",
                        location=f"blob:{sha[:10]} ({', '.join(yaml_paths[:3])})",
                        detail="Unencrypted last-applied-configuration annotation in SOPS file",
                    )
                )
                break

    if "{{" not in text and "kind:" in text and "Secret" in text:
        try:
            docs = list(yaml.safe_load_all(text))
        except yaml.YAMLError:
            docs = []
        for doc in docs:
            if isinstance(doc, dict) and doc.get("kind") == "Secret" and "sops" not in doc:
                findings.append(
                    Finding(
                        category="plaintext-secret",
                        location=f"blob:{sha[:10]} ({', '.join(yaml_paths[:3])})",
                        detail="Plaintext Kubernetes Secret manifest without SOPS encryption",
                    )
                )
                break

    return findings


def _check_commits(
    repo: Path,
    config: GateConfig,
    compiled_regexes: list[re.Pattern[str]],
) -> list[Finding]:
    findings: list[Finding] = []
    raw = _git(
        repo,
        "log",
        "--all",
        "--format=%H%x1f%ae%x1f%ce%x1f%B%x1e",
    ).decode("utf-8", errors="replace")

    lower_literals = [lit.lower() for lit in config.forbidden_literals if lit]
    forbidden_emails = set(config.forbidden_emails)

    for record in raw.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author_email, committer_email, message = parts
        if author_email.lower() in forbidden_emails:
            findings.append(
                Finding(
                    category="forbidden-email",
                    location=f"commit:{sha[:10]}",
                    detail="Author email matches forbidden email list",
                )
            )
        if committer_email.lower() in forbidden_emails:
            findings.append(
                Finding(
                    category="forbidden-email",
                    location=f"commit:{sha[:10]}",
                    detail="Committer email matches forbidden email list",
                )
            )
        msg_lower = message.lower()
        for idx, lit in enumerate(lower_literals):
            if lit in msg_lower:
                findings.append(
                    Finding(
                        category="forbidden-commit-message",
                        location=f"commit:{sha[:10]}",
                        detail=f"Commit message matches forbidden literal #{idx}",
                    )
                )
        for pat in compiled_regexes:
            if pat.search(message):
                findings.append(
                    Finding(
                        category="forbidden-commit-message",
                        location=f"commit:{sha[:10]}",
                        detail=f"Commit message matches forbidden regex {pat.pattern!r}",
                    )
                )
    return findings


def _check_trufflehog(repo: Path) -> list[Finding]:
    abs_repo = repo.resolve()
    proc = subprocess.run(
        [
            "trufflehog",
            "git",
            f"file://{abs_repo}",
            "--results=verified,unknown,unverified",
            "--json",
            "--fail",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return []
    findings: list[Finding] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if "DetectorName" in obj:
            git_meta = obj.get("SourceMetadata", {}).get("Data", {}).get("Git", {})
            commit = str(git_meta.get("commit", ""))[:10]
            file_path = str(git_meta.get("file", ""))
            findings.append(
                Finding(
                    category="trufflehog",
                    location=f"commit:{commit} ({file_path})",
                    detail=f"Detector={obj['DetectorName']} verified={obj.get('Verified', False)}",
                )
            )
    if not findings:
        stderr_snippet = proc.stderr.strip()[:200]
        findings.append(
            Finding(
                category="trufflehog",
                location=str(abs_repo),
                detail=f"trufflehog exited with code {proc.returncode}: {stderr_snippet}",
            )
        )
    return findings


def scan_repository(
    repo: Path,
    config: GateConfig,
    *,
    skip_trufflehog: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    compiled_regexes = [re.compile(r, re.IGNORECASE) for r in config.forbidden_regexes]
    lower_literals = [lit.lower() for lit in config.forbidden_literals if lit]

    findings.extend(_check_commits(repo, config, compiled_regexes))

    rev_list = _git(repo, "rev-list", "--objects", "--all").decode("utf-8", errors="replace")
    blob_paths: dict[str, set[str]] = defaultdict(set)
    for line in rev_list.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            blob_paths[parts[0]].add(parts[1])

    # Batch object types via cat-file --batch-check for speed
    shas = sorted(blob_paths.keys())
    if shas:
        batch_in = ("\n".join(shas) + "\n").encode("utf-8")
        batch_out = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
            input=batch_in,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", errors="replace")
        obj_types: dict[str, str] = {}
        for line in batch_out.splitlines():
            entry_parts = line.split()
            if len(entry_parts) == 2:
                obj_types[entry_parts[0]] = entry_parts[1]
    else:
        obj_types = {}

    for sha in shas:
        paths = sorted(blob_paths[sha])
        for file_path in paths:
            for glob_pat in config.forbidden_path_globs:
                if fnmatch.fnmatch(file_path, glob_pat):
                    findings.append(
                        Finding(
                            category="forbidden-path",
                            location=f"blob:{sha[:10]} ({file_path})",
                            detail=f"Path matches forbidden glob {glob_pat!r}",
                        )
                    )

        if obj_types.get(sha) != "blob":
            continue
        blob = _git(repo, "cat-file", "blob", sha)
        if b"\x00" in blob[:4096]:
            continue
        text = blob.decode("utf-8", errors="ignore")
        findings.extend(_check_yaml_blob(sha, paths, text))

        text_lower = text.lower()
        for idx, lit in enumerate(lower_literals):
            if lit in text_lower:
                findings.append(
                    Finding(
                        category="forbidden-content",
                        location=f"blob:{sha[:10]} ({', '.join(paths[:3])})",
                        detail=f"Blob matches forbidden literal #{idx}",
                    )
                )
        for pat in compiled_regexes:
            if pat.search(text):
                findings.append(
                    Finding(
                        category="forbidden-content",
                        location=f"blob:{sha[:10]} ({', '.join(paths[:3])})",
                        detail=f"Blob matches forbidden regex {pat.pattern!r}",
                    )
                )

    if not skip_trufflehog:
        findings.extend(_check_trufflehog(repo))

    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-Publish History Gate")
    parser.add_argument("--repo", required=True, type=Path, help="Path to Git repository")
    parser.add_argument("--config", type=Path, default=None, help="JSON config of forbidden rules")
    parser.add_argument(
        "--skip-trufflehog",
        action="store_true",
        help="Skip TruffleHog subprocess check (for unit tests)",
    )
    args = parser.parse_args(argv)

    config = _load_config(args.config)
    findings = scan_repository(args.repo, config, skip_trufflehog=args.skip_trufflehog)
    if findings:
        for f in findings:
            print(f"[{f.category}] {f.location}: {f.detail}", file=sys.stderr)
        print(f"FAIL: {len(findings)} history gate finding(s) in {args.repo}", file=sys.stderr)
        return 1
    print(f"PASS: 0 history gate findings in {args.repo}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
