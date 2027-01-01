#!/usr/bin/env python3
"""Contract tests for pinned chart versions, supersync image pinning, and runner hardening."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLUSTER_ROOT = REPO_ROOT / "clusters" / "my-cluster"
APPS_DIR = CLUSTER_ROOT / "releases" / "apps"

EXACT_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")

EXPECTED_PINNED_HELM_RELEASES = (
    CLUSTER_ROOT / "releases" / "reflector.yaml",
    APPS_DIR / "alloy.yaml",
    APPS_DIR / "forgejo-runner.yaml",
    APPS_DIR / "kube-prometheus-stack.yaml",
    APPS_DIR / "loki.yaml",
    APPS_DIR / "pgadmin.yaml",
    APPS_DIR / "renovate.yaml",
    APPS_DIR / "zot.yaml",
)


def _load_doc(path: Path, kind: str, name: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        meta = doc.get("metadata")
        if doc.get("kind") == kind and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in {path}")


def _load_first_kind(path: Path, kind: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        if doc.get("kind") == kind:
            return doc
    raise AssertionError(f"Resource kind {kind} not found in {path}")


class SupplyChainHardeningTests(unittest.TestCase):
    def test_helm_releases_pin_exact_chart_version(self) -> None:
        for path in EXPECTED_PINNED_HELM_RELEASES:
            doc = _load_first_kind(path, "HelmRelease")
            version = doc.get("spec", {}).get("chart", {}).get("spec", {}).get("version")
            self.assertIsInstance(
                version,
                str,
                f"{path.relative_to(REPO_ROOT)}: chart.spec.version must be a pinned string",
            )
            self.assertRegex(
                version,
                EXACT_SEMVER_RE,
                f"{path.relative_to(REPO_ROOT)}: chart.spec.version {version!r} "
                "must be exact semver",
            )

    def test_flux_operator_ocirepository_pins_exact_tag(self) -> None:
        oci = _load_doc(
            CLUSTER_ROOT / "infrastructure" / "flux-operator.yaml",
            "OCIRepository",
            "flux-operator",
        )
        ref = oci.get("spec", {}).get("ref", {})
        self.assertNotIn(
            "semver",
            ref,
            "flux-operator OCIRepository should pin ref.tag for Renovate",
        )
        tag = ref.get("tag")
        self.assertIsInstance(tag, str, "flux-operator OCIRepository ref.tag must be a string")
        self.assertRegex(tag, EXACT_SEMVER_RE, f"unexpected flux-operator ref.tag: {tag!r}")

    def test_supersync_pins_release_tag_with_if_not_present(self) -> None:
        hr = _load_doc(APPS_DIR / "supersync.yaml", "HelmRelease", "supersync")
        image = hr.get("spec", {}).get("values", {}).get("image", {})
        self.assertEqual(image.get("pullPolicy"), "IfNotPresent")
        tag = image.get("tag")
        self.assertIsInstance(tag, str, "supersync image.tag must be a string")
        self.assertRegex(
            tag,
            RELEASE_TAG_RE,
            f"supersync image.tag must be a release tag, got {tag!r}",
        )

    def test_forgejo_runner_narrows_valid_volumes_and_drops_ubuntu_latest_label(self) -> None:
        hr = _load_doc(APPS_DIR / "forgejo-runner.yaml", "HelmRelease", "forgejo-runner")
        file_cfg = (
            hr.get("spec", {})
            .get("values", {})
            .get("runner", {})
            .get("config", {})
            .get("file", {})
        )
        labels = file_cfg.get("runner", {}).get("labels", [])
        container = file_cfg.get("container", {})
        valid_volumes = container.get("valid_volumes", [])

        self.assertTrue(labels, "forgejo-runner must declare at least one runner label")
        for label in labels:
            self.assertFalse(
                str(label).startswith("ubuntu-latest:"),
                "privileged docker-socket runner must not claim default "
                f"ubuntu-latest label: {label!r}",
            )

        self.assertEqual(
            valid_volumes,
            ["/var/run/docker.sock"],
            "forgejo-runner valid_volumes must be narrowed to "
            f"['/var/run/docker.sock'], got {valid_volumes!r}",
        )

    def test_renovate_flux_manager_scans_cluster_manifests(self) -> None:
        cfg = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
        patterns = cfg.get("flux", {}).get("managerFilePatterns", [])
        self.assertTrue(patterns, "renovate.json must configure flux.managerFilePatterns")
        sample = "clusters/my-cluster/releases/reflector.yaml"
        self.assertTrue(
            any(re.search(p.strip("/"), sample) for p in patterns if isinstance(p, str)),
            f"flux.managerFilePatterns {patterns!r} must match {sample!r}",
        )
        self.assertIn("**/*.enc.yaml", cfg.get("ignorePaths", []))


if __name__ == "__main__":
    unittest.main()
