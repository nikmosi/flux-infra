#!/usr/bin/env python3
"""Contract tests for manifest hygiene and dead-config removal."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLUSTER_ROOT = REPO_ROOT / "clusters" / "my-cluster"


def _load_doc(path: Path, kind: str, name: str) -> dict[str, Any]:
    docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
    for doc in docs:
        meta = doc.get("metadata")
        if doc.get("kind") == kind and isinstance(meta, dict) and meta.get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in {path}")


def _resource_names(path: Path, kind: str) -> set[str]:
    return {
        str(doc["metadata"]["name"])
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("kind") == kind
    }


def _collect_helm_repo_refs(root: Path) -> set[str]:
    refs: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            source_ref = node.get("sourceRef")
            if (
                isinstance(source_ref, dict)
                and source_ref.get("kind") == "HelmRepository"
                and isinstance(source_ref.get("name"), str)
            ):
                refs.add(source_ref["name"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for path in sorted(root.rglob("*.yaml")):
        if path.name.endswith(".enc.yaml"):
            continue
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            walk(doc)
    return refs


class ManifestHygieneTests(unittest.TestCase):
    def test_traefik_has_no_mail_entrypoints_and_keeps_forgejo_ssh(self) -> None:
        hr = _load_doc(
            CLUSTER_ROOT / "infrastructure" / "traefik" / "traefik-helmrelease.yaml",
            "HelmRelease",
            "traefik",
        )
        ports: dict[str, Any] = hr["spec"]["values"]["ports"]
        mail_ports = sorted(name for name in ports if name.startswith("mail-"))
        self.assertEqual(mail_ports, [], f"dead mail-* Traefik entryPoints remain: {mail_ports}")
        self.assertEqual(
            ports.get("forgejo-ssh"),
            {
                "port": 8022,
                "expose": {"default": True},
                "exposedPort": 22,
                "protocol": "TCP",
            },
        )

    def test_all_helm_repositories_are_referenced(self) -> None:
        # Checks the Public GitOps Contour only (Private Operational Overlay is out of repo).
        declared = _resource_names(
            CLUSTER_ROOT / "sources" / "helm-repositories.yaml",
            "HelmRepository",
        )
        referenced = _collect_helm_repo_refs(CLUSTER_ROOT)
        unused = sorted(declared - referenced)
        self.assertEqual(unused, [], f"unused HelmRepository entries remain: {unused}")

    def test_lldap_data_pvc_retained_and_wired_to_longhorn_low(self) -> None:
        pvc = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "pvcs.yaml",
            "PersistentVolumeClaim",
            "lldap-data",
        )
        self.assertEqual(pvc["spec"].get("storageClassName"), "longhorn-low")

        lldap_hr = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "lldap.yaml",
            "HelmRelease",
            "lldap",
        )
        storage_class = (
            lldap_hr["spec"]["values"]
            .get("lldap", {})
            .get("persistence", {})
            .get("storageClass")
        )
        self.assertEqual(storage_class, "longhorn-low")

    def test_zot_manifest_excludes_helm_docs_table(self) -> None:
        zot_text = (CLUSTER_ROOT / "releases" / "apps" / "zot.yaml").read_text(encoding="utf-8")
        self.assertNotIn("helm-docs", zot_text)
        self.assertNotIn("## Values", zot_text)
        self.assertNotIn("| Key | Type | Default | Description |", zot_text)

    def test_redundant_flux_fields_removed(self) -> None:
        forgesync = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgesync.yaml",
            "HelmRelease",
            "forgesync",
        )
        self.assertNotIn("upgrade", forgesync["spec"])

        supersync = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "supersync.yaml",
            "HelmRelease",
            "supersync",
        )
        self.assertNotIn("suspend", supersync["spec"])

        releases_ks = _load_doc(
            CLUSTER_ROOT / "kustomizations" / "stages.yaml",
            "Kustomization",
            "releases",
        )
        self.assertNotIn("postBuild", releases_ks["spec"])

    def test_image_update_commit_template_typo_fixed(self) -> None:
        image_auto = _load_doc(
            CLUSTER_ROOT / "sources" / "image-update-automation.yaml",
            "ImageUpdateAutomation",
            "flux-system",
        )
        template = image_auto["spec"]["git"]["commit"]["messageTemplate"]
        self.assertEqual(template, "chore(ci): update image tags [bot]")

    def test_forgesync_uses_zot_image_and_target_scoped_env(self) -> None:
        hr = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgesync.yaml",
            "HelmRelease",
            "forgesync",
        )
        values: dict[str, Any] = hr["spec"]["values"]
        self.assertEqual(values["image"].get("repository"), "zot.xinfra.ru/forgesync")
        self.assertNotIn("env", values)
        for target_name in ("github", "codeberg"):
            target_env = values["targets"][target_name]["env"]
            self.assertIn({"name": "TZ", "value": "Asia/Novosibirsk"}, target_env)

    def test_forgejo_injects_db_password_via_subchart_config_and_drops_dead_extra_env(
        self,
    ) -> None:
        hr = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgejo.yaml",
            "HelmRelease",
            "forgejo",
        )
        values: dict[str, Any] = hr["spec"]["values"]
        self.assertNotIn("extraEnv", values)
        additional_envs = values["forgejo"]["gitea"].get("additionalConfigFromEnvs", [])
        self.assertIn(
            {
                "name": "FORGEJO__database__PASSWD",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": "forgejo-db-user",
                        "key": "password",
                    }
                },
            },
            additional_envs,
        )

    def test_lldap_and_locust_drop_dead_top_level_extra_env(self) -> None:
        lldap_hr = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "lldap.yaml",
            "HelmRelease",
            "lldap",
        )
        self.assertNotIn("extraEnv", lldap_hr["spec"]["values"])

        locust_hr = _load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "locust.yaml",
            "HelmRelease",
            "locust",
        )
        locust_values: dict[str, Any] = locust_hr["spec"]["values"]
        self.assertNotIn("extraEnv", locust_values)
        self.assertEqual(
            locust_values.get("locust", {}).get("loadtest", {}).get("environment", {}).get("TZ"),
            "Asia/Novosibirsk",
        )

    def test_authelia_single_chart_ingressroute_and_no_unused_ntfy(self) -> None:
        authelia_path = CLUSTER_ROOT / "releases" / "apps" / "authelia.yaml"
        docs = [
            d
            for d in yaml.safe_load_all(authelia_path.read_text(encoding="utf-8"))
            if isinstance(d, dict)
        ]
        self.assertEqual(
            [d.get("kind") for d in docs],
            ["HelmRelease"],
            "authelia.yaml must not define a competing manual IngressRoute alongside HelmRelease",
        )

        ingress = docs[0]["spec"]["values"]["ingress"]
        self.assertTrue(ingress.get("enabled"), "authelia ingress must be enabled")
        traefik_crd = ingress.get("traefikCRD", {})
        self.assertTrue(traefik_crd.get("enabled"), "authelia ingress.traefikCRD must be enabled")
        self.assertFalse(
            traefik_crd.get("disableIngressRoute", False),
            "authelia must use chart-managed IngressRoute instead of standard Ingress",
        )

        rules = docs[0]["spec"]["values"]["configMap"]["access_control"]["rules"]
        domains = [d for rule in rules for d in rule.get("domain", [])]
        self.assertNotIn("ntfy.xinfra.ru", domains, "unused ntfy.xinfra.ru rule must be removed")

        clients = docs[0]["spec"]["values"]["configMap"]["identity_providers"]["oidc"]["clients"]
        for client in clients:
            for field in ("audience", "redirect_uris"):
                for entry in client.get(field, []):
                    self.assertNotIn(
                        "mcp-ntfy",
                        str(entry),
                        f"unused mcp-ntfy entry remains in OIDC client {client.get('client_id')}",
                    )


if __name__ == "__main__":
    unittest.main()
