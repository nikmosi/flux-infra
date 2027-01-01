#!/usr/bin/env python3
"""Unit tests for shared YAML manifest loader helpers."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from manifest_test_helpers import load_doc, load_first_kind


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


if __name__ == "__main__":
    unittest.main()
