#!/usr/bin/env python3
"""Contract tests for manifest hygiene and dead-config removal."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from manifest_test_helpers import CLUSTER_ROOT, load_doc, load_docs, render_kustomize


def _resource_names(path: Path, kind: str) -> set[str]:
    return {
        str(doc["metadata"]["name"])
        for doc in load_docs(path)
        if doc.get("kind") == kind
    }


def _find_manifest_paths(kind: str, namespace: str, name: str) -> list[str]:
    matches: list[str] = []
    for path in sorted(CLUSTER_ROOT.rglob("*.yaml")):
        if path.name.endswith(".enc.yaml"):
            continue
        for doc in load_docs(path):
            meta = doc.get("metadata") or {}
            if (
                doc.get("kind") == kind
                and meta.get("namespace") == namespace
                and meta.get("name") == name
            ):
                matches.append(str(path.relative_to(CLUSTER_ROOT)))
    return matches


def _authelia_access_control_rules() -> list[dict[str, Any]]:
    authelia_hr = load_doc(
        CLUSTER_ROOT / "releases" / "apps" / "authelia.yaml",
        "HelmRelease",
        "authelia",
    )
    rules: list[dict[str, Any]] = authelia_hr["spec"]["values"]["configMap"]["access_control"][
        "rules"
    ]
    return rules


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
        for doc in load_docs(path):
            walk(doc)
    return refs


class ManifestHygieneTests(unittest.TestCase):
    def test_traefik_has_no_mail_entrypoints_and_keeps_forgejo_ssh(self) -> None:
        hr = load_doc(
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

    def test_traefik_uses_create_replace_crds(self) -> None:
        hr = load_doc(
            CLUSTER_ROOT / "infrastructure" / "traefik" / "traefik-helmrelease.yaml",
            "HelmRelease",
            "traefik",
        )
        self.assertEqual(hr["spec"]["install"].get("crds"), "CreateReplace")
        self.assertEqual(hr["spec"]["upgrade"].get("crds"), "CreateReplace")

    def test_traefik_pod_disruption_budget_is_top_level(self) -> None:
        hr = load_doc(
            CLUSTER_ROOT / "infrastructure" / "traefik" / "traefik-helmrelease.yaml",
            "HelmRelease",
            "traefik",
        )
        values = hr["spec"]["values"]
        self.assertNotIn("podDisruptionBudget", values.get("deployment", {}))
        self.assertEqual(
            values.get("podDisruptionBudget"),
            {"enabled": True, "minAvailable": 1},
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

    def test_lldap_data_pvc_owned_solely_by_helmrelease_and_wired_to_longhorn(self) -> None:
        duplicates = _find_manifest_paths("PersistentVolumeClaim", "security", "lldap-data")
        self.assertEqual(
            duplicates,
            [],
            f"lldap-data PVC must be owned solely by LLDAP HelmRelease: {duplicates}",
        )

        lldap_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "lldap.yaml",
            "HelmRelease",
            "lldap",
        )
        persistence = lldap_hr["spec"]["values"].get("lldap", {}).get("persistence", {})
        self.assertIs(persistence.get("enabled"), True)
        self.assertEqual(persistence.get("storageClass"), "longhorn")
        update_strategy = lldap_hr["spec"]["values"].get("lldap", {}).get("updateStrategy", {})
        self.assertEqual(update_strategy.get("type"), "Recreate")

    def test_vaultwarden_uses_recreate_strategy_for_rwo_pvc(self) -> None:
        vw_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "vaultwarden.yaml",
            "HelmRelease",
            "vaultwarden",
        )
        data = vw_hr["spec"]["values"].get("storage", {}).get("data", {})
        self.assertEqual(data.get("accessMode"), "ReadWriteOnce")
        self.assertEqual(vw_hr["spec"]["values"].get("strategy", {}).get("type"), "Recreate")

    def test_zot_manifest_excludes_helm_docs_table(self) -> None:
        zot_path = CLUSTER_ROOT / "releases" / "apps" / "zot.yaml"
        zot_text = zot_path.read_text(encoding="utf-8")
        self.assertNotIn("helm-docs", zot_text)
        self.assertNotIn("## Values", zot_text)
        self.assertNotIn("| Key | Type | Default | Description |", zot_text)
        self.assertNotIn("nginx.ingress.kubernetes.io", zot_text)

        hr = load_doc(zot_path, "HelmRelease", "zot")
        values = hr["spec"]["values"]
        for dead_key in (
            "httproute",
            "listenerset",
            "serviceHeadless",
            "authHeader",
            "extraVolumeMounts",
            "extraVolumes",
            "initContainers",
            "extraContainers",
            "extraArgs",
            "podAnnotations",
            "podLabels",
            "deploymentAnnotations",
            "priorityClassName",
            "dnsConfig",
        ):
            self.assertNotIn(dead_key, values, f"dead no-op key {dead_key!r} remains in zot.yaml")
        for dead_svc_key in (
            "internalTrafficPolicy",
            "externalTrafficPolicy",
            "trafficDistribution",
        ):
            self.assertNotIn(dead_svc_key, values["service"])
        self.assertNotIn("annotations", values["serviceAccount"])
        self.assertNotIn("name", values["serviceAccount"])
        self.assertNotIn("annotations", values["ingress"])
        self.assertIn("secretFiles", values)
        self.assertIsNone(values["secretFiles"])
        self.assertFalse(values["mountSecret"])
        self.assertEqual(len(values["externalSecrets"]), 3)
        self.assertTrue(values["persistence"])
        self.assertTrue(values["metrics"]["enabled"])
        self.assertTrue(values["ingress"]["enabled"])

    def test_namespaces_has_no_commented_duplicate_database_block(self) -> None:
        ns_path = CLUSTER_ROOT / "infrastructure" / "namespaces" / "namespaces.yaml"
        ns_text = ns_path.read_text(encoding="utf-8")
        self.assertNotIn("#   name: database", ns_text)
        load_doc(ns_path, "Namespace", "database")

    def test_database_namespace_has_pss_enforce_label(self) -> None:
        ns_path = CLUSTER_ROOT / "infrastructure" / "namespaces" / "namespaces.yaml"
        ns = load_doc(ns_path, "Namespace", "database")
        enforce = ns.get("metadata", {}).get("labels", {}).get("pod-security.kubernetes.io/enforce")
        self.assertIn(
            enforce,
            ("baseline", "restricted"),
            f"database namespace must enforce baseline or restricted PSS, got {enforce!r}",
        )

    def test_redundant_flux_fields_removed(self) -> None:
        forgesync = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgesync.yaml",
            "HelmRelease",
            "forgesync",
        )
        self.assertNotIn("upgrade", forgesync["spec"])

        supersync = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "supersync.yaml",
            "HelmRelease",
            "supersync",
        )
        self.assertNotIn("suspend", supersync["spec"])

        releases_ks = load_doc(
            CLUSTER_ROOT / "kustomizations" / "stages.yaml",
            "Kustomization",
            "releases",
        )
        self.assertNotIn("postBuild", releases_ks["spec"])

    def test_image_update_commit_template_typo_fixed(self) -> None:
        image_auto = load_doc(
            CLUSTER_ROOT / "sources" / "image-update-automation.yaml",
            "ImageUpdateAutomation",
            "flux-system",
        )
        template = image_auto["spec"]["git"]["commit"]["messageTemplate"]
        self.assertEqual(template, "chore(ci): update image tags [bot]")

    def test_forgesync_uses_zot_image_and_target_scoped_env(self) -> None:
        hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgesync.yaml",
            "HelmRelease",
            "forgesync",
        )
        values: dict[str, Any] = hr["spec"]["values"]
        self.assertEqual(values["image"].get("repository"), "zot.xinfra.ru/forgesync")
        self.assertNotIn("env", values)
        for target_name in ("github", "codeberg"):
            target_env = values["targets"][target_name]["env"]
            self.assertIn({"name": "TZ", "value": "${TIMEZONE}"}, target_env)
        self.assertNotIn("podSecurityContext", values)
        self.assertNotIn("securityContext", values)

    def test_forgejo_injects_db_password_via_subchart_config_and_drops_dead_extra_env(
        self,
    ) -> None:
        hr = load_doc(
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
        lldap_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "lldap.yaml",
            "HelmRelease",
            "lldap",
        )
        self.assertNotIn("extraEnv", lldap_hr["spec"]["values"])

        locust_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "locust.yaml",
            "HelmRelease",
            "locust",
        )
        locust_values: dict[str, Any] = locust_hr["spec"]["values"]
        self.assertNotIn("extraEnv", locust_values)
        self.assertEqual(
            locust_values.get("locust", {}).get("loadtest", {}).get("environment", {}).get("TZ"),
            "${TIMEZONE}",
        )

    def test_authelia_single_chart_ingressroute_and_no_unused_ntfy(self) -> None:
        authelia_path = CLUSTER_ROOT / "releases" / "apps" / "authelia.yaml"
        docs = load_docs(authelia_path)
        self.assertEqual(
            [d.get("kind") for d in docs],
            ["HelmRelease"],
            "authelia.yaml must not define a competing manual IngressRoute alongside HelmRelease",
        )

        ingress = docs[0]["spec"]["values"]["ingress"]
        self.assertTrue(ingress.get("enabled"), "authelia ingress must be enabled")
        traefik_crd = ingress.get("traefikCRD", {})
        self.assertTrue(traefik_crd.get("enabled"), "authelia ingress.traefikCRD must be enabled")
        self.assertEqual(
            traefik_crd.get("strategy"),
            "wrr",
            "authelia ingress.traefikCRD.strategy must use wrr instead of deprecated RoundRobin",
        )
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

    def test_longhorn_ui_enforces_authelia_2fa_and_mtls(self) -> None:
        route_doc = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "longhorn.yaml",
            "IngressRoute",
            "longhorn",
        )
        routes: list[dict[str, Any]] = route_doc["spec"]["routes"]
        ui_routes = [r for r in routes if "longhorn.xinfra.ru" in str(r.get("match", ""))]
        self.assertEqual(len(ui_routes), 1, "expected a single IngressRoute rule for longhorn UI")

        middlewares: list[dict[str, Any]] = ui_routes[0].get("middlewares", [])
        authelia_mw = {"name": "forwardauth-authelia", "namespace": "security"}
        buffering_mw = {"name": "longhorn-buffering", "namespace": "longhorn-system"}
        self.assertIn(
            authelia_mw,
            middlewares,
            "Longhorn UI IngressRoute must attach Authelia forward-auth middleware",
        )
        self.assertIn(
            buffering_mw,
            middlewares,
            "Longhorn UI IngressRoute must keep longhorn-buffering middleware",
        )
        self.assertLess(
            middlewares.index(authelia_mw),
            middlewares.index(buffering_mw),
            "Authelia forward-auth must run before longhorn-buffering",
        )
        self.assertEqual(
            route_doc["spec"]["tls"]["options"],
            {"name": "mtls-strict", "namespace": "networking"},
            "Longhorn UI IngressRoute must keep mtls-strict TLS options",
        )

        rules = _authelia_access_control_rules()
        longhorn_policies = [
            rule.get("policy")
            for rule in rules
            if "longhorn.xinfra.ru" in rule.get("domain", [])
        ]
        self.assertEqual(
            longhorn_policies,
            ["two_factor"],
            "Authelia must enforce two_factor policy for longhorn.xinfra.ru",
        )

    def test_forgejo_storage_pvc_owned_solely_by_standalone_manifest(self) -> None:
        owners = _find_manifest_paths(
            "PersistentVolumeClaim",
            "developer-tools",
            "forgejo-storage-rwo",
        )
        self.assertEqual(
            owners,
            ["releases/apps/pvcs.yaml"],
            f"forgejo-storage-rwo PVC must have a single standalone owner: {owners}",
        )
        pvc = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "pvcs.yaml",
            "PersistentVolumeClaim",
            "forgejo-storage-rwo",
        )
        self.assertEqual(pvc["metadata"]["namespace"], "developer-tools")
        self.assertEqual(
            (pvc["metadata"].get("annotations") or {}).get("kustomize.toolkit.fluxcd.io/prune"),
            "disabled",
        )

        forgejo_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "forgejo.yaml",
            "HelmRelease",
            "forgejo",
        )
        persistence = forgejo_hr["spec"]["values"]["forgejo"]["persistence"]
        self.assertEqual(persistence.get("claimName"), "forgejo-storage-rwo")
        self.assertIs(persistence.get("enabled", True), True)
        self.assertIs(
            persistence.get("create"),
            False,
            "forgejo HelmRelease must disable chart-side PVC creation for forgejo-storage-rwo",
        )

    def test_forwardauth_authelia_owned_solely_by_authelia_helmrelease(self) -> None:
        duplicates = _find_manifest_paths("Middleware", "security", "forwardauth-authelia")
        self.assertEqual(
            duplicates,
            [],
            "forwardauth-authelia Middleware must be owned solely by Authelia HelmRelease: "
            f"{duplicates}",
        )

        authelia_hr = load_doc(
            CLUSTER_ROOT / "releases" / "apps" / "authelia.yaml",
            "HelmRelease",
            "authelia",
        )
        self.assertIs(
            authelia_hr["spec"]["values"]["ingress"]["traefikCRD"].get("enabled"),
            True,
            "authelia HelmRelease must render Traefik CRD Middlewares",
        )

    def test_authelia_omits_dead_prometheus_and_loki_rules(self) -> None:
        domains = [d for rule in _authelia_access_control_rules() for d in rule.get("domain", [])]
        for dead_domain in ("prometheus.xinfra.ru", "loki.xinfra.ru"):
            self.assertNotIn(
                dead_domain,
                domains,
                f"dead Authelia access_control rule for {dead_domain} must be removed",
            )

    def test_rabbitmq_topology_declares_plane_and_twitch_sub_bot_resources(self) -> None:
        topo_path = CLUSTER_ROOT / "releases" / "apps" / "rabbitmq-topology.yaml"
        docs = load_docs(topo_path)
        by_key = {
            (doc.get("kind"), doc.get("metadata", {}).get("name")): doc
            for doc in docs
        }
        expected_tenants = (
            ("plane", "plane-rabbitmq-user"),
            ("twitch-sub-bot", "twitch-sub-bot-rabbitmq-user"),
        )
        for tenant, secret_name in expected_tenants:
            vhost_name = f"lab-rabbitmq-vhost-{tenant}"
            user_name = f"lab-rabbitmq-user-{tenant}"
            perm_name = f"lab-rabbitmq-perm-{tenant}"

            self.assertIn(
                ("Vhost", vhost_name),
                by_key,
                f"active RabbitMQ Vhost missing: {vhost_name}",
            )
            vhost = by_key[("Vhost", vhost_name)]
            self.assertEqual(vhost["metadata"].get("namespace"), "messaging")
            self.assertEqual(vhost["spec"].get("name"), tenant)
            self.assertEqual(
                vhost["spec"].get("rabbitmqClusterReference", {}).get("name"),
                "lab-rabbitmq",
            )

            self.assertIn(
                ("User", user_name),
                by_key,
                f"active RabbitMQ User missing: {user_name}",
            )
            user = by_key[("User", user_name)]
            self.assertEqual(user["metadata"].get("namespace"), "messaging")
            self.assertEqual(
                user["spec"].get("rabbitmqClusterReference", {}).get("name"),
                "lab-rabbitmq",
            )
            self.assertEqual(
                user["spec"].get("importCredentialsSecret", {}).get("name"),
                secret_name,
            )

            self.assertIn(
                ("Permission", perm_name),
                by_key,
                f"active RabbitMQ Permission missing: {perm_name}",
            )
            perm = by_key[("Permission", perm_name)]
            self.assertEqual(perm["metadata"].get("namespace"), "messaging")
            self.assertEqual(perm["spec"].get("vhost"), tenant)
            self.assertEqual(
                perm["spec"].get("userReference", {}).get("name"),
                user_name,
            )
            self.assertEqual(
                perm["spec"].get("permissions"),
                {"configure": ".*", "write": ".*", "read": ".*"},
            )
            self.assertEqual(
                perm["spec"].get("rabbitmqClusterReference", {}).get("name"),
                "lab-rabbitmq",
            )

    def test_substituted_stages_use_timezone_variable(self) -> None:
        offenders: list[str] = []
        for subdir in ("apps", "operators"):
            for path in sorted((CLUSTER_ROOT / "releases" / subdir).rglob("*.yaml")):
                if path.name.endswith(".enc.yaml"):
                    continue
                if "Asia/Novosibirsk" in path.read_text(encoding="utf-8"):
                    offenders.append(str(path.relative_to(CLUSTER_ROOT)))
        self.assertEqual(
            offenders,
            [],
            f"hardcoded Asia/Novosibirsk remains in substituted stages: {offenders}",
        )

    def test_helmrelease_defaults_are_consolidated_in_shared_component(self) -> None:
        component_dir = CLUSTER_ROOT / "patches" / "helmrelease-defaults"
        component_kustomization = component_dir / "kustomization.yaml"
        component_patch = component_dir / "helmrelease-defaults.yaml"
        self.assertTrue(
            component_kustomization.exists(),
            f"missing shared Component kustomization: {component_kustomization}",
        )
        self.assertTrue(
            component_patch.exists(),
            f"missing shared Component patch: {component_patch}",
        )
        self.assertEqual(
            load_docs(component_kustomization)[0].get("kind"),
            "Component",
            "shared HelmRelease defaults must be a Kustomize Component",
        )

        for legacy in (
            CLUSTER_ROOT / "releases" / "apps" / "patches" / "helmrelease-defaults.yaml",
            CLUSTER_ROOT / "releases" / "operators" / "patches" / "helmrelease-defaults.yaml",
        ):
            self.assertFalse(
                legacy.exists(),
                f"legacy duplicated HelmRelease defaults patch remains: {legacy}",
            )

        expected_ignore = [
            {
                "paths": [
                    "/status",
                    "/metadata/generation",
                    "/metadata/managedFields",
                    "/metadata/annotations",
                ],
                "target": {"kind": ".*"},
            }
        ]
        rendered_by_name: dict[tuple[str, str], dict[str, Any]] = {}
        for stage in (
            CLUSTER_ROOT / "infrastructure",
            CLUSTER_ROOT / "releases",
            CLUSTER_ROOT / "releases" / "operators",
            CLUSTER_ROOT / "releases" / "apps",
        ):
            docs = render_kustomize(stage)
            hrs = [doc for doc in docs if doc.get("kind") == "HelmRelease"]
            self.assertTrue(hrs, f"no HelmReleases rendered for stage {stage}")
            for hr in hrs:
                meta = hr.get("metadata") or {}
                key = (str(meta.get("namespace", "")), str(meta.get("name", "")))
                rendered_by_name[key] = hr
                spec = hr.get("spec") or {}
                drift = spec.get("driftDetection") or {}
                self.assertEqual(
                    drift.get("mode"),
                    "enabled",
                    f"{stage.name}/{key}: driftDetection.mode must be enabled",
                )
                self.assertEqual(
                    drift.get("ignore"),
                    expected_ignore,
                    f"{stage.name}/{key}: driftDetection.ignore mismatch",
                )
                self.assertEqual(
                    spec.get("install", {}).get("remediation", {}).get("retries"),
                    3,
                    f"{stage.name}/{key}: install.remediation.retries must be 3",
                )
                self.assertEqual(
                    spec.get("upgrade", {}).get("remediation", {}).get("retries"),
                    3,
                    f"{stage.name}/{key}: upgrade.remediation.retries must be 3",
                )

        traefik_spec = rendered_by_name[("networking", "traefik")]["spec"]
        self.assertEqual(traefik_spec["install"].get("crds"), "CreateReplace")
        self.assertEqual(traefik_spec["install"].get("timeout"), "10m")
        self.assertEqual(traefik_spec["upgrade"].get("crds"), "CreateReplace")
        self.assertEqual(traefik_spec["upgrade"].get("timeout"), "10m")
        self.assertEqual(traefik_spec["upgrade"]["strategy"].get("name"), "RetryOnFailure")

        flux_op_spec = rendered_by_name[("flux-system", "flux-operator")]["spec"]
        self.assertEqual(flux_op_spec["upgrade"]["strategy"].get("name"), "RetryOnFailure")

        offenders: list[str] = []
        for path in sorted(CLUSTER_ROOT.rglob("*.yaml")):
            rel = path.relative_to(CLUSTER_ROOT)
            if "patches" in rel.parts or path.name.endswith(".enc.yaml"):
                continue
            for doc in load_docs(path):
                if doc.get("kind") != "HelmRelease":
                    continue
                spec = doc.get("spec") or {}
                if (
                    "driftDetection" in spec
                    or "remediation" in (spec.get("install") or {})
                    or "remediation" in (spec.get("upgrade") or {})
                ):
                    offenders.append(str(rel))
        self.assertEqual(
            offenders,
            [],
            f"inline HelmRelease driftDetection/remediation blocks remain: {offenders}",
        )

    def test_longhorn_retains_pvcs(self) -> None:
        hr = load_doc(
            CLUSTER_ROOT / "releases" / "operators" / "longhorn.yaml",
            "HelmRelease",
            "longhorn",
        )
        self.assertEqual(hr["spec"]["values"]["persistence"].get("reclaimPolicy"), "Retain")


if __name__ == "__main__":
    unittest.main()
