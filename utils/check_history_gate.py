#!/usr/bin/env python3
"""Pre-Publish History Gate: exhaustive black-box scanner across full Git history."""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import threading
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import yaml


@dataclass
class GateConfig:
    forbidden_emails: frozenset[str] = field(default_factory=frozenset)
    forbidden_path_globs: tuple[str, ...] = ()
    forbidden_literals: tuple[str, ...] = ()
    forbidden_regexes: tuple[re.Pattern[str], ...] = ()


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
        forbidden_emails=frozenset(str(x).lower() for x in raw.get("forbidden_emails", [])),
        forbidden_path_globs=tuple(str(x) for x in raw.get("forbidden_path_globs", [])),
        forbidden_literals=tuple(
            str(x).lower() for x in raw.get("forbidden_literals", []) if str(x)
        ),
        forbidden_regexes=tuple(
            re.compile(str(r), re.IGNORECASE) for r in raw.get("forbidden_regexes", [])
        ),
    )


def _match_forbidden_text(
    text: str,
    config: GateConfig,
    *,
    category: str,
    location: str,
    subject: str,
) -> list[Finding]:
    findings: list[Finding] = []
    text_lower = text.lower()
    for idx, lit in enumerate(config.forbidden_literals):
        if lit in text_lower:
            findings.append(
                Finding(
                    category=category,
                    location=location,
                    detail=f"{subject} matches forbidden literal #{idx}",
                )
            )
    for pat in config.forbidden_regexes:
        if pat.search(text):
            findings.append(
                Finding(
                    category=category,
                    location=location,
                    detail=f"{subject} matches forbidden regex {pat.pattern!r}",
                )
            )
    return findings


_SOPS_ENC_RE = re.compile(r"^ENC\[[A-Za-z0-9_]+,[^\n\r\]]+\]$")
_KIND_SECRET_RE = re.compile(
    r"""(?:^\s*|[{,]\s*)['"]?kind['"]?\s*:\s*['"]?Secret['"]?\b""",
    re.MULTILINE,
)


def _is_sops_encrypted(value: Any) -> bool:
    return isinstance(value, str) and bool(_SOPS_ENC_RE.fullmatch(value.strip()))


def _has_unencrypted_secret_data(doc: dict[str, Any]) -> bool:
    for field_name in ("data", "stringData"):
        section = doc.get(field_name)
        if section is None:
            continue
        if not isinstance(section, dict):
            return True
        for value in section.values():
            if value is None or value == "":
                continue
            if not _is_sops_encrypted(value):
                return True
    return False


def _has_unencrypted_last_applied(node: Any) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if "last-applied-configuration" in str(key):
                if not _is_sops_encrypted(value):
                    return True
            elif _has_unencrypted_last_applied(value):
                return True
    elif isinstance(node, list):
        return any(_has_unencrypted_last_applied(item) for item in node)
    return False


def _is_helm_template_path(path: str) -> bool:
    return path.startswith("templates/") or "/templates/" in path


def _check_yaml_blob(sha: str, paths: list[str], text: str) -> list[Finding]:
    findings: list[Finding] = []
    yaml_paths = [
        p for p in paths if p.endswith((".yaml", ".yml")) and not _is_helm_template_path(p)
    ]
    if not yaml_paths:
        return findings

    has_last_applied = "last-applied-configuration" in text
    has_secret_hint = "kind" in text and "Secret" in text
    if not has_last_applied and not has_secret_hint:
        return findings

    location = f"blob:{sha[:10]} ({', '.join(yaml_paths[:3])})"
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        if has_last_applied:
            findings.append(
                Finding(
                    category="unencrypted-last-applied-configuration",
                    location=location,
                    detail=(
                        "Malformed YAML blob contains last-applied-configuration (failing closed)"
                    ),
                )
            )
        if has_secret_hint and _KIND_SECRET_RE.search(text):
            findings.append(
                Finding(
                    category="malformed-secret-yaml",
                    location=location,
                    detail="Malformed YAML blob declares kind: Secret (failing closed)",
                )
            )
        return findings

    if has_last_applied and any(_has_unencrypted_last_applied(doc) for doc in docs):
        findings.append(
            Finding(
                category="unencrypted-last-applied-configuration",
                location=location,
                detail="Unencrypted last-applied-configuration annotation in YAML file",
            )
        )

    if has_secret_hint:
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") != "Secret":
                continue
            if "sops" not in doc:
                findings.append(
                    Finding(
                        category="plaintext-secret",
                        location=location,
                        detail="Plaintext Kubernetes Secret manifest without SOPS encryption",
                    )
                )
                break
            if _has_unencrypted_secret_data(doc):
                findings.append(
                    Finding(
                        category="unencrypted-secret-data",
                        location=location,
                        detail=(
                            "SOPS Secret manifest contains unencrypted data or stringData values"
                        ),
                    )
                )
                break

    return findings


def _check_commits(repo: Path, config: GateConfig) -> list[Finding]:
    findings: list[Finding] = []
    raw = _git(
        repo,
        "log",
        "--all",
        "--format=%H%x1f%ae%x1f%ce%x1f%B%x1e",
    ).decode("utf-8", errors="replace")

    for record in raw.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        parts = record.split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author_email, committer_email, message = parts
        loc = f"commit:{sha[:10]}"
        if author_email.lower() in config.forbidden_emails:
            findings.append(
                Finding(
                    category="forbidden-email",
                    location=loc,
                    detail="Author email matches forbidden email list",
                )
            )
        if committer_email.lower() in config.forbidden_emails:
            findings.append(
                Finding(
                    category="forbidden-email",
                    location=loc,
                    detail="Committer email matches forbidden email list",
                )
            )
        findings.extend(
            _match_forbidden_text(
                message,
                config,
                category="forbidden-commit-message",
                location=loc,
                subject="Commit message",
            )
        )
    return findings


def _check_all_paths(repo: Path, config: GateConfig) -> list[Finding]:
    if not config.forbidden_path_globs:
        return []
    findings: list[Finding] = []
    raw = _git(
        repo,
        "-c",
        "core.quotepath=false",
        "log",
        "--all",
        "-m",
        "--pretty=format:",
        "--name-only",
        "-z",
    ).decode("utf-8", errors="replace")
    all_paths = sorted({entry.strip("\r\n") for entry in raw.split("\x00") if entry.strip("\r\n")})
    for file_path in all_paths:
        for glob_pat in config.forbidden_path_globs:
            if fnmatch.fnmatch(file_path, glob_pat):
                findings.append(
                    Finding(
                        category="forbidden-path",
                        location=f"path:{file_path}",
                        detail=f"Path matches forbidden glob {glob_pat!r}",
                    )
                )
    return findings


def _read_exact(stream: IO[bytes], size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise RuntimeError(
                f"Unexpected EOF from git cat-file --batch ({remaining} bytes remaining)"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _iter_blobs(repo: Path, blob_shas: list[str]) -> Iterator[tuple[str, bytes]]:
    if not blob_shas:
        return
    cmd = ["git", "-C", str(repo), "cat-file", "--batch"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    assert proc.stderr is not None

    payload = ("\n".join(blob_shas) + "\n").encode("utf-8")

    def _feed_stdin(stdin: IO[bytes]) -> None:
        try:
            stdin.write(payload)
        except BrokenPipeError:
            pass
        finally:
            stdin.close()

    writer = threading.Thread(target=_feed_stdin, args=(proc.stdin,), daemon=True)
    writer.start()
    try:
        while True:
            header_line = proc.stdout.readline()
            if not header_line:
                break
            parts = header_line.decode("utf-8", errors="replace").strip().split()
            if len(parts) < 3 or parts[1] == "missing":
                continue
            sha, obj_type, size_str = parts[0], parts[1], parts[2]
            blob = _read_exact(proc.stdout, int(size_str))
            _read_exact(proc.stdout, 1)  # trailing LF delimiter
            if obj_type == "blob":
                yield sha, blob
    finally:
        proc.stdout.close()
        stderr_bytes = proc.stderr.read()
        proc.stderr.close()
        writer.join()
        returncode = proc.wait()
    if returncode != 0:
        raise subprocess.CalledProcessError(returncode, cmd, stderr=stderr_bytes)


def _collect_blob_paths(repo: Path) -> dict[str, set[str]]:
    raw = _git(
        repo,
        "-c",
        "core.quotepath=false",
        "log",
        "--all",
        "-m",
        "--root",
        "--pretty=format:",
        "--raw",
        "--no-abbrev",
        "--no-renames",
        "-z",
    ).decode("utf-8", errors="replace")
    blob_paths: dict[str, set[str]] = defaultdict(set)
    tokens = raw.split("\x00")
    idx = 0
    while idx < len(tokens):
        meta = tokens[idx].lstrip("\r\n")
        if not meta or not meta.startswith(":") or idx + 1 >= len(tokens):
            idx += 1
            continue
        path = tokens[idx + 1]
        idx += 2
        fields = meta[1:].split()
        if len(fields) < 5:
            continue
        src_mode, dst_mode, src_sha, dst_sha = fields[:4]
        for mode, sha in ((src_mode, src_sha), (dst_mode, dst_sha)):
            if mode not in ("000000", "040000", "160000") and set(sha) != {"0"}:
                blob_paths[sha].add(path)
    return blob_paths


def _check_blobs(repo: Path, config: GateConfig) -> list[Finding]:
    findings: list[Finding] = []
    blob_paths = _collect_blob_paths(repo)

    shas = sorted(blob_paths.keys())
    obj_types: dict[str, str] = {}
    if shas:
        batch_in = ("\n".join(shas) + "\n").encode("utf-8")
        batch_out = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
            input=batch_in,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8", errors="replace")
        for line in batch_out.splitlines():
            entry_parts = line.split()
            if len(entry_parts) == 2:
                obj_types[entry_parts[0]] = entry_parts[1]

    blob_shas = [sha for sha in shas if obj_types.get(sha) == "blob"]
    for sha, blob in _iter_blobs(repo, blob_shas):
        paths = sorted(blob_paths[sha])
        if b"\x00" in blob[:4096]:
            continue
        text = blob.decode("utf-8", errors="ignore")
        findings.extend(_check_yaml_blob(sha, paths, text))
        findings.extend(
            _match_forbidden_text(
                text,
                config,
                category="forbidden-content",
                location=f"blob:{sha[:10]} ({', '.join(paths[:3])})",
                subject="Blob",
            )
        )
    return findings


def _extract_trufflehog_git_meta(obj: dict[str, Any]) -> dict[str, Any]:
    src = obj.get("SourceMetadata")
    if not isinstance(src, dict):
        return {}
    data = src.get("Data")
    if not isinstance(data, dict):
        return {}
    git_meta = data.get("Git")
    return git_meta if isinstance(git_meta, dict) else {}


def _check_trufflehog(repo: Path) -> list[Finding]:
    abs_repo = repo.resolve()
    try:
        proc = subprocess.run(
            [
                "trufflehog",
                "git",
                abs_repo.as_uri(),
                "--results=verified,unknown,unverified",
                "--json",
                "--fail",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return [
            Finding(
                category="trufflehog",
                location=str(abs_repo),
                detail="trufflehog executable not found in PATH",
            )
        ]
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
        if isinstance(obj, dict) and "DetectorName" in obj:
            git_meta = _extract_trufflehog_git_meta(obj)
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
    findings.extend(_check_commits(repo, config))
    findings.extend(_check_all_paths(repo, config))
    findings.extend(_check_blobs(repo, config))
    if not skip_trufflehog:
        findings.extend(_check_trufflehog(repo))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pre-Publish History Gate")
    parser.add_argument(
        "--repo",
        action="append",
        required=True,
        type=Path,
        dest="repos",
        help="Path to Git repository (repeatable)",
    )
    parser.add_argument("--config", type=Path, default=None, help="JSON config of forbidden rules")
    parser.add_argument(
        "--skip-trufflehog",
        action="store_true",
        help="Skip TruffleHog subprocess check (for unit tests)",
    )
    args = parser.parse_args(argv)

    config = _load_config(args.config)
    exit_code = 0
    for repo in args.repos:
        findings = scan_repository(repo, config, skip_trufflehog=args.skip_trufflehog)
        if findings:
            for f in findings:
                print(f"[{f.category}] {f.location}: {f.detail}", file=sys.stderr)
            print(f"FAIL: {len(findings)} history gate finding(s) in {repo}", file=sys.stderr)
            exit_code = 1
        else:
            print(f"PASS: 0 history gate findings in {repo}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
