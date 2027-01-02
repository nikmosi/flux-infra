"""Shared paths, YAML document loaders, and Kustomize helpers for manifest tests."""

from __future__ import annotations

import functools
import os
import subprocess
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLUSTER_ROOT = REPO_ROOT / "clusters" / "my-cluster"
RELEASES_ROOT = CLUSTER_ROOT / "releases"
APPS_DIR = RELEASES_ROOT / "apps"
OPERATORS_DIR = RELEASES_ROOT / "operators"


def load_docs(path: Path) -> tuple[dict[str, Any], ...]:
    """Load all mapping documents from a YAML file, skipping non-mapping docs."""
    return tuple(
        doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(doc, dict)
    )


def load_doc(path: Path, kind: str, name: str) -> dict[str, Any]:
    for doc in load_docs(path):
        meta = doc.get("metadata")
        if doc.get("kind") == kind and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in {path}")


def load_first_kind(path: Path, kind: str) -> dict[str, Any]:
    for doc in load_docs(path):
        if doc.get("kind") == kind:
            return doc
    raise AssertionError(f"Resource kind {kind} not found in {path}")


@functools.cache
def render_kustomize(directory: Path) -> tuple[dict[str, Any], ...]:
    """Build a Kustomize directory and return rendered mapping documents."""
    result = subprocess.run(
        ["kustomize", "build", str(directory)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"kustomize build {directory} failed:\n{result.stderr}")
    return tuple(doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict))


def clean_git_env(*exclude_keys: str) -> dict[str, str]:
    """Return a copy of os.environ without GIT_* variables or extra excluded keys."""
    excluded = set(exclude_keys)
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and key not in excluded
    }


def run_git(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    exclude_env: tuple[str, ...] = (),
) -> str:
    """Run git in repo with a sanitized environment and return stripped stdout."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=clean_git_env(*exclude_env) if env is None else env,
    )
    return proc.stdout.strip()
