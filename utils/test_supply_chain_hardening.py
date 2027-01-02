#!/usr/bin/env python3
"""Contract tests for pinned chart versions, supersync image pinning, and runner hardening."""

from __future__ import annotations

import json
import re
import unittest

import migrate_pvc
from manifest_test_helpers import (
    APPS_DIR,
    CLUSTER_ROOT,
    OPERATORS_DIR,
    RELEASES_ROOT,
    REPO_ROOT,
    load_doc,
    load_docs,
    load_first_kind,
)

EXACT_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
PINNED_ACT_LABEL_RE = re.compile(
    r"^ubuntu-dind:docker://catthehacker/ubuntu:act-\d{2}\.\d{2}-\d{8}(@sha256:[0-9a-f]{64})?$"
)
PINNED_ALPINE_IMAGE_RE = re.compile(r"^alpine:\d+\.\d+\.\d+(@sha256:[0-9a-f]{64})?$")


def _find_pull_policy_always(obj: object, prefix: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if key in {"pullPolicy", "imagePullPolicy"} and value == "Always":
                hits.append(path)
            else:
                hits.extend(_find_pull_policy_always(value, path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_find_pull_policy_always(item, f"{prefix}[{idx}]"))
    return hits

EXPECTED_PINNED_HELM_RELEASES = (
    RELEASES_ROOT / "reflector.yaml",
    OPERATORS_DIR / "kube-prometheus-stack.yaml",
    APPS_DIR / "alloy.yaml",
    APPS_DIR / "forgejo-runner.yaml",
    APPS_DIR / "loki.yaml",
    APPS_DIR / "pgadmin.yaml",
    APPS_DIR / "renovate.yaml",
    APPS_DIR / "zot.yaml",
)


class SupplyChainHardeningTests(unittest.TestCase):
    def test_helm_releases_pin_exact_chart_version(self) -> None:
        for path in EXPECTED_PINNED_HELM_RELEASES:
            doc = load_first_kind(path, "HelmRelease")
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
        oci = load_doc(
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
        hr = load_doc(APPS_DIR / "supersync.yaml", "HelmRelease", "supersync")
        image = hr.get("spec", {}).get("values", {}).get("image", {})
        self.assertEqual(image.get("pullPolicy"), "IfNotPresent")
        tag = image.get("tag")
        self.assertIsInstance(tag, str, "supersync image.tag must be a string")
        self.assertRegex(
            tag,
            RELEASE_TAG_RE,
            f"supersync image.tag must be a release tag, got {tag!r}",
        )

    def test_forgesync_pins_release_tag(self) -> None:
        hr = load_doc(APPS_DIR / "forgesync.yaml", "HelmRelease", "forgesync")
        tag = hr.get("spec", {}).get("values", {}).get("image", {}).get("tag")
        self.assertIsInstance(tag, str, "forgesync must declare an explicit image.tag string")
        self.assertRegex(
            tag,
            RELEASE_TAG_RE,
            f"forgesync image.tag must be pinned, got {tag!r}",
        )

    def test_forgejo_runner_narrows_valid_volumes_and_drops_ubuntu_latest_label(self) -> None:
        hr = load_doc(APPS_DIR / "forgejo-runner.yaml", "HelmRelease", "forgejo-runner")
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

    def test_forgejo_runner_pins_act_image_tag(self) -> None:
        hr = load_doc(APPS_DIR / "forgejo-runner.yaml", "HelmRelease", "forgejo-runner")
        labels = (
            hr.get("spec", {})
            .get("values", {})
            .get("runner", {})
            .get("config", {})
            .get("file", {})
            .get("runner", {})
            .get("labels", [])
        )
        self.assertTrue(labels, "forgejo-runner must declare at least one runner label")
        for label in labels:
            self.assertNotIn(
                ":act-latest",
                str(label),
                f"forgejo-runner label must not use floating :act-latest tag: {label!r}",
            )
        dind_labels = [str(label) for label in labels if str(label).startswith("ubuntu-dind:")]
        self.assertTrue(dind_labels, "forgejo-runner must declare ubuntu-dind label")
        for label in dind_labels:
            self.assertRegex(
                label,
                PINNED_ACT_LABEL_RE,
                f"ubuntu-dind label must use a pinned act tag/digest, got {label!r}",
            )

    def test_cluster_releases_avoid_pull_policy_always(self) -> None:
        offenders: list[str] = []
        for path in sorted(RELEASES_ROOT.rglob("*.yaml")):
            for doc in load_docs(path):
                for hit in _find_pull_policy_always(doc):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{hit}")
        self.assertEqual(
            offenders,
            [],
            f"Pinned releases must use IfNotPresent instead of Always: {offenders!r}",
        )

    def test_migrate_pvc_pins_alpine_image(self) -> None:
        self.assertRegex(
            migrate_pvc.MIGRATOR_IMAGE,
            PINNED_ALPINE_IMAGE_RE,
            f"migrate_pvc.MIGRATOR_IMAGE must be pinned, got {migrate_pvc.MIGRATOR_IMAGE!r}",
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
