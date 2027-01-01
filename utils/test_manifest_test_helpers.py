#!/usr/bin/env python3
"""Unit tests for shared YAML manifest loader helpers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from manifest_test_helpers import (
    APPS_DIR,
    CLUSTER_ROOT,
    OPERATORS_DIR,
    RELEASES_ROOT,
    REPO_ROOT,
    load_doc,
    load_docs,
    load_first_kind,
    render_kustomize,
)


class ManifestTestHelpersTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.manifest = Path(self._tmp.name) / "multi.yaml"
        self.manifest.write_text(
            "---\n"
            "# empty document\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: Namespace\n"
            "metadata:\n"
            "  name: alpha\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: settings\n"
            "data:\n"
            "  key: value\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: Namespace\n"
            "metadata:\n"
            "  name: beta\n",
            encoding="utf-8",
        )

    def test_load_docs_returns_mapping_tuple_skipping_non_mappings(self) -> None:
        mixed = Path(self._tmp.name) / "mixed.yaml"
        mixed.write_text(
            "---\n"
            "# empty\n"
            "---\n"
            "- a-list-item\n"
            "---\n"
            "just-a-scalar\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: Namespace\n"
            "metadata:\n"
            "  name: alpha\n"
            "---\n"
            "apiVersion: v1\n"
            "kind: ConfigMap\n"
            "metadata:\n"
            "  name: settings\n",
            encoding="utf-8",
        )
        docs = load_docs(mixed)
        self.assertIsInstance(docs, tuple)
        self.assertEqual(
            [(doc["kind"], doc["metadata"]["name"]) for doc in docs],
            [("Namespace", "alpha"), ("ConfigMap", "settings")],
        )

    def test_load_doc_returns_matching_kind_and_name(self) -> None:
        doc = load_doc(self.manifest, "Namespace", "beta")
        self.assertEqual(doc["kind"], "Namespace")
        self.assertEqual(doc["metadata"]["name"], "beta")

    def test_load_doc_raises_when_missing(self) -> None:
        with self.assertRaisesRegex(AssertionError, r"Namespace/gamma"):
            load_doc(self.manifest, "Namespace", "gamma")

    def test_load_first_kind_returns_first_matching_document(self) -> None:
        doc = load_first_kind(self.manifest, "Namespace")
        self.assertEqual(doc["metadata"]["name"], "alpha")

    def test_load_first_kind_raises_when_missing(self) -> None:
        with self.assertRaisesRegex(AssertionError, r"Secret"):
            load_first_kind(self.manifest, "Secret")

    def test_shared_repo_path_constants_point_to_existing_directories(self) -> None:
        expected = {
            CLUSTER_ROOT: Path("clusters/my-cluster"),
            RELEASES_ROOT: Path("clusters/my-cluster/releases"),
            APPS_DIR: Path("clusters/my-cluster/releases/apps"),
            OPERATORS_DIR: Path("clusters/my-cluster/releases/operators"),
        }
        self.assertTrue((REPO_ROOT / "utils" / "manifest_test_helpers.py").is_file())
        for path, rel in expected.items():
            self.assertEqual(path.relative_to(REPO_ROOT), rel)
            self.assertTrue(path.is_dir(), f"expected directory to exist: {path}")

    def test_render_kustomize_builds_overlay_and_raises_on_failure(self) -> None:
        self.addCleanup(render_kustomize.cache_clear)
        overlay = Path(self._tmp.name) / "overlay"
        overlay.mkdir()
        (overlay / "resource.yaml").write_text(
            "apiVersion: v1\n"
            "kind: Namespace\n"
            "metadata:\n"
            "  name: demo\n",
            encoding="utf-8",
        )
        (overlay / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "resources:\n"
            "  - resource.yaml\n",
            encoding="utf-8",
        )
        docs = render_kustomize(overlay)
        self.assertIsInstance(docs, tuple)
        self.assertEqual(
            [(d["kind"], d["metadata"]["name"]) for d in docs],
            [("Namespace", "demo")],
        )

        broken = Path(self._tmp.name) / "broken"
        broken.mkdir()
        (broken / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\n"
            "kind: Kustomization\n"
            "resources:\n"
            "  - does-not-exist.yaml\n",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(AssertionError, rf"kustomize build {broken}"):
            render_kustomize(broken)


if __name__ == "__main__":
    unittest.main()
