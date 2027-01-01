"""Shared YAML document loaders for Kubernetes and Flux manifest tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


def load_doc(path: Path, kind: str, name: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        meta = doc.get("metadata")
        if doc.get("kind") == kind and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in {path}")


def load_first_kind(path: Path, kind: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        if doc.get("kind") == kind:
            return doc
    raise AssertionError(f"Resource kind {kind} not found in {path}")
