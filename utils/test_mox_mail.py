#!/usr/bin/env python3
"""Contract tests for the Mox mail server deployment (issues #73, #74, #75, #76, #103)."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import yaml

from manifest_test_helpers import APPS_DIR, CLUSTER_ROOT, load_doc, load_docs, render_kustomize

MOX_MANIFEST = APPS_DIR / "mox.yaml"
MOX_NAMESPACE = "apps-mail"
NAMESPACES_MANIFEST = CLUSTER_ROOT / "infrastructure" / "namespaces" / "namespaces.yaml"
APPS_KUSTOMIZATION = APPS_DIR / "kustomization.yaml"
MOX_SECRET = CLUSTER_ROOT / "secrets" / "mox.enc.yaml"
MOX_SECRET_NAME = "mox-secrets"
SMTP2GO_SECRET = CLUSTER_ROOT / "secrets" / "mox-smtp2go.enc.yaml"
SMTP2GO_SECRET_NAME = "mox-smtp2go-secrets"
MOX_MINIMAL_CAPABILITIES = ["SETUID", "SETGID", "CHOWN", "DAC_OVERRIDE"]
REQUIRED_SECRET_KEYS = (
    "admin-password",
    "nikmosi-password",
    "cluster-smtp-password",
)
REQUIRED_SMTP2GO_KEYS = (
    "username",
    "password",
)


def _simulate_flux_postbuild(text: str, vars_map: dict[str, str]) -> str:
    """Simulate Flux postBuild substitution ($$ -> literal $, ${VAR} -> value or '')."""
    pattern = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?:[^}]*)\}")

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token == "$$":
            return "$"
        return vars_map.get(match.group(1), "")

    return pattern.sub(_replace, text)


def _mox_deployment() -> dict[str, Any]:
    return load_doc(MOX_MANIFEST, "Deployment", "mox")


def _assert_restricted_container(container: dict[str, Any]) -> None:
    sc = container.get("securityContext", {})
    assert sc.get("runAsNonRoot") is True, f"{container['name']} must set runAsNonRoot: true"
    assert sc.get("runAsUser") == 1000, f"{container['name']} must run as UID 1000"
    assert sc.get("runAsGroup") == 1000, f"{container['name']} must run as GID 1000"
    assert sc.get("allowPrivilegeEscalation") is False, (
        f"{container['name']} must forbid privilege escalation"
    )
    assert sc.get("readOnlyRootFilesystem") is True, (
        f"{container['name']} must use readOnlyRootFilesystem: true"
    )
    assert sc.get("capabilities", {}).get("drop") == ["ALL"], (
        f"{container['name']} must drop ALL capabilities"
    )


class MoxMailCoreTests(unittest.TestCase):
    def test_mox_namespace_is_baseline_while_apps_remains_restricted(self) -> None:
        apps_ns = load_doc(NAMESPACES_MANIFEST, "Namespace", "apps")
        self.assertEqual(
            apps_ns.get("metadata", {}).get("labels", {}).get("pod-security.kubernetes.io/enforce"),
            "restricted",
        )
        mail_ns = load_doc(NAMESPACES_MANIFEST, "Namespace", MOX_NAMESPACE)
        self.assertEqual(
            mail_ns.get("metadata", {}).get("labels", {}).get("pod-security.kubernetes.io/enforce"),
            "baseline",
        )

    def test_mox_listed_in_apps_kustomization(self) -> None:
        kustomization = load_docs(APPS_KUSTOMIZATION)[0]
        self.assertIn("mox.yaml", kustomization.get("resources", []))

    def test_mox_pvc_uses_replicated_longhorn_storage_with_prune_disabled(self) -> None:
        pvc = load_doc(MOX_MANIFEST, "PersistentVolumeClaim", "mox-data")
        self.assertEqual(pvc["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(
            pvc["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/prune"),
            "disabled",
        )
        spec = pvc["spec"]
        self.assertEqual(spec["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(spec["storageClassName"], "longhorn")
        self.assertEqual(spec["resources"]["requests"]["storage"], "10Gi")

    def test_mox_deployment_is_single_replica_recreate_with_root_start_and_restricted_init(
        self,
    ) -> None:
        dep = _mox_deployment()
        self.assertEqual(dep["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(dep["spec"]["replicas"], 1)
        self.assertEqual(dep["spec"]["strategy"]["type"], "Recreate")

        pod_spec = dep["spec"]["template"]["spec"]
        pod_sc = pod_spec["securityContext"]
        self.assertNotIn("runAsNonRoot", pod_sc)
        self.assertNotIn("runAsUser", pod_sc)
        self.assertNotIn("runAsGroup", pod_sc)
        self.assertEqual(pod_sc.get("fsGroup"), 1000)
        self.assertEqual(pod_sc.get("fsGroupChangePolicy"), "OnRootMismatch")
        self.assertEqual(pod_sc.get("seccompProfile", {}).get("type"), "RuntimeDefault")

        for init_container in pod_spec.get("initContainers", []):
            _assert_restricted_container(init_container)
            resources = init_container.get("resources", {})
            for section in ("requests", "limits"):
                block = resources.get(section, {})
                self.assertTrue(
                    block.get("cpu"),
                    f"{init_container['name']} missing resources.{section}.cpu",
                )
                self.assertTrue(
                    block.get("memory"),
                    f"{init_container['name']} missing resources.{section}.memory",
                )

        mox = next(c for c in pod_spec["containers"] if c["name"] == "mox")
        mox_sc = mox.get("securityContext", {})
        self.assertIs(mox_sc.get("runAsNonRoot"), False)
        self.assertEqual(mox_sc.get("runAsUser"), 0)
        self.assertEqual(mox_sc.get("runAsGroup"), 0)
        self.assertIs(mox_sc.get("readOnlyRootFilesystem"), True)
        self.assertIs(mox_sc.get("allowPrivilegeEscalation"), False)
        self.assertEqual(mox_sc.get("capabilities", {}).get("drop"), ["ALL"])
        self.assertEqual(mox_sc.get("capabilities", {}).get("add"), MOX_MINIMAL_CAPABILITIES)
        self.assertEqual(mox["image"], "r.xmox.nl/mox:v0.0.18")
        self.assertEqual(mox.get("command"), ["/bin/mox"])
        self.assertEqual(mox.get("args"), ["-config", "/mox/config/mox.conf", "serve"])
        self.assertEqual(mox["resources"]["requests"]["memory"], "64Mi")
        self.assertEqual(mox["resources"]["limits"]["memory"], "256Mi")

        for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
            self.assertIn(probe_name, mox, f"mox container must define {probe_name}")

        # Verify probes target the dedicated internal health endpoint on port 8010.
        self.assertEqual(mox["readinessProbe"]["httpGet"]["path"], "/health")
        self.assertEqual(mox["readinessProbe"]["httpGet"]["port"], 8010)
        self.assertEqual(mox["livenessProbe"]["httpGet"]["path"], "/health")
        self.assertEqual(mox["livenessProbe"]["httpGet"]["port"], 8010)

    def test_mox_mounts_existing_wildcard_tls_secret_without_duplicate_certificate(self) -> None:
        docs = load_docs(MOX_MANIFEST)
        self.assertFalse(
            any(d.get("kind") == "Certificate" for d in docs),
            "must reuse wildcard-xinfra-ru-tls instead of creating a duplicate Certificate",
        )

        dep = _mox_deployment()
        pod_spec = dep["spec"]["template"]["spec"]
        tls_vol = next(v for v in pod_spec["volumes"] if v["name"] == "tls")
        self.assertEqual(tls_vol["secret"]["secretName"], "wildcard-xinfra-ru-tls")

        mox = next(c for c in pod_spec["containers"] if c["name"] == "mox")
        tls_mount = next(m for m in mox["volumeMounts"] if m["name"] == "tls")
        self.assertEqual(tls_mount["mountPath"], "/tls")
        self.assertTrue(tls_mount.get("readOnly"))

    def test_mox_config_templates_use_strict_tabs_and_configure_listeners_catchall_antispam(
        self,
    ) -> None:
        cm = load_doc(MOX_MANIFEST, "ConfigMap", "mox-config-templates")
        self.assertEqual(cm["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(
            cm["metadata"].get("annotations", {}).get("kustomize.toolkit.fluxcd.io/substitute"),
            "disabled",
        )

        mox_conf: str = cm["data"]["mox.conf"]
        domains_conf: str = cm["data"]["domains.conf"]

        for name, content in (("mox.conf", mox_conf), ("domains.conf", domains_conf)):
            for lineno, line in enumerate(content.splitlines(), start=1):
                if line.startswith(" "):
                    self.fail(f"{name}:{lineno} must use tab indentation, not leading spaces")

        # Static listeners and TLS wiring.
        self.assertIn("Hostname: mail.xinfra.ru", mox_conf)
        self.assertIn("User: 1000", mox_conf)
        self.assertIn("NoFixPermissions: true", mox_conf)
        self.assertIn("CertFile: /tls/tls.crt", mox_conf)
        self.assertIn("KeyFile: /tls/tls.key", mox_conf)
        self.assertIn("Port: 2525", mox_conf)
        self.assertIn("Port: 1465", mox_conf)
        self.assertIn("Port: 1993", mox_conf)
        self.assertIn("Port: 1587", mox_conf)
        self.assertIn("WebmailHTTP:", mox_conf)
        self.assertIn("Port: 8080", mox_conf)
        self.assertIn("AdminHTTP:", mox_conf)
        self.assertIn("Port: 8081", mox_conf)
        self.assertIn("MetricsHTTP:", mox_conf)
        self.assertIn("Port: 8010", mox_conf)
        self.assertIn("Forwarded: true", mox_conf)
        self.assertIn("DNSBLs:", mox_conf)

        # No placeholder passwords leaked into ConfigMap.
        self.assertNotIn("CHANGE_ME", mox_conf)
        self.assertNotIn("CHANGE_ME", domains_conf)

        # Dynamic domain, mailbox, catch-all, antispam, and internal SMTP account.
        self.assertIn("xinfra.ru:", domains_conf)
        self.assertIn("nikmosi@xinfra.ru:", domains_conf)
        self.assertIn("@xinfra.ru:", domains_conf)
        self.assertIn("JunkFilter:", domains_conf)
        self.assertIn("AutomaticJunkFlags:", domains_conf)
        self.assertIn("cluster-smtp:", domains_conf)

    def test_mox_internal_service_exposes_expected_ports_and_is_cluster_ip(self) -> None:
        svc = load_doc(MOX_MANIFEST, "Service", "mox")
        self.assertEqual(svc["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(svc["spec"]["type"], "ClusterIP")
        self.assertEqual(svc["spec"]["selector"], {"app.kubernetes.io/name": "mox"})

        port_map = {p["name"]: (p["port"], p["targetPort"]) for p in svc["spec"]["ports"]}
        self.assertEqual(port_map["submission"], (587, 1587))
        self.assertEqual(port_map["smtp"], (2525, 2525))
        self.assertEqual(port_map["submissions"], (1465, 1465))
        self.assertEqual(port_map["imaps"], (1993, 1993))
        self.assertEqual(port_map["webmail"], (8080, 8080))
        self.assertEqual(port_map["admin"], (8081, 8081))

    def test_mox_external_loadbalancer_exposes_only_mail_ports_on_10_10_0_3(self) -> None:
        svc = load_doc(MOX_MANIFEST, "Service", "mox-external")
        self.assertEqual(svc["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(svc["metadata"].get("labels", {}).get("app.kubernetes.io/name"), "mox")
        self.assertEqual(
            svc["metadata"].get("annotations", {}).get("lbipam.cilium.io/ips"),
            "10.10.0.3",
        )
        self.assertEqual(svc["spec"]["type"], "LoadBalancer")
        self.assertEqual(svc["spec"].get("externalTrafficPolicy"), "Local")
        self.assertEqual(svc["spec"]["selector"], {"app.kubernetes.io/name": "mox"})

        ports = svc["spec"]["ports"]
        port_map = {p["name"]: (p["port"], p["targetPort"], p.get("protocol")) for p in ports}
        self.assertEqual(
            port_map,
            {
                "smtp": (25, 2525, "TCP"),
                "submissions": (465, 1465, "TCP"),
                "imaps": (993, 1993, "TCP"),
            },
        )
        for p in ports:
            self.assertGreater(p["targetPort"], 1024, f"{p['name']} targetPort must be non-root")

        exposed = {p["port"] for p in ports} | {p["targetPort"] for p in ports}
        for internal_port in (1587, 8080, 8081, 8010):
            self.assertNotIn(
                internal_port,
                exposed,
                f"internal port {internal_port} must not be exposed on mox-external",
            )

    def _assert_sops_secret_encrypted(
        self,
        path: Path,
        secret_name: str,
        expected_keys: tuple[str, ...],
    ) -> None:
        self.assertTrue(path.exists(), f"missing {path}")
        doc = load_doc(path, "Secret", secret_name)
        self.assertEqual(doc["metadata"]["namespace"], MOX_NAMESPACE)
        self.assertEqual(doc.get("type"), "Opaque")
        self.assertIn("sops", doc, f"{path.name} must contain SOPS metadata")

        entries: dict[str, object] = {}
        for field in ("data", "stringData"):
            block = doc.get(field)
            if isinstance(block, dict):
                entries.update(block)

        for key in expected_keys:
            self.assertIn(key, entries, f"missing encrypted key {key!r}")
            self.assertTrue(str(entries[key]).startswith("ENC["), f"{key} must be SOPS-encrypted")

    def test_mox_secrets_are_sops_encrypted_and_not_exposed_in_init_config(self) -> None:
        self._assert_sops_secret_encrypted(MOX_SECRET, MOX_SECRET_NAME, REQUIRED_SECRET_KEYS)

        dep = _mox_deployment()
        init_c = dep["spec"]["template"]["spec"]["initContainers"][0]
        env_names = {e["name"] for e in init_c.get("env", [])}
        for unused_env in (
            "MOX_ADMIN_PASSWORD",
            "MOX_NIKMOSI_PASSWORD",
            "MOX_CLUSTER_SMTP_PASSWORD",
        ):
            self.assertNotIn(unused_env, env_names)

    def test_smtp2go_secret_is_sops_encrypted_and_wired_into_init_config(self) -> None:
        self._assert_sops_secret_encrypted(
            SMTP2GO_SECRET,
            SMTP2GO_SECRET_NAME,
            REQUIRED_SMTP2GO_KEYS,
        )

        dep = _mox_deployment()
        init_c = dep["spec"]["template"]["spec"]["initContainers"][0]
        env_by_name = {e["name"]: e for e in init_c.get("env", [])}
        for env_name, secret_key in (
            ("SMTP2GO_USERNAME", "username"),
            ("SMTP2GO_PASSWORD", "password"),
        ):
            self.assertIn(env_name, env_by_name)
            self.assertNotIn("value", env_by_name[env_name])
            self.assertEqual(
                env_by_name[env_name]["valueFrom"]["secretKeyRef"],
                {"name": SMTP2GO_SECRET_NAME, "key": secret_key},
            )

        script = init_c["command"][-1]
        self.assertIn("__SMTP2GO_USERNAME__", script)
        self.assertIn("__SMTP2GO_PASSWORD__", script)
        self.assertIn("must be non-empty", script)
        self.assertIn("must not contain newlines", script)
        self.assertIn("chmod 0600 /mox/config/mox.conf", script)
        code_lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
        self.assertFalse(any("sed " in line for line in code_lines))

    def test_mox_config_templates_configure_smtp2go_transport_and_routes(self) -> None:
        cm = load_doc(MOX_MANIFEST, "ConfigMap", "mox-config-templates")
        mox_conf: str = cm["data"]["mox.conf"]
        domains_conf: str = cm["data"]["domains.conf"]

        # Outbound SMTP2GO transport with explicit PLAIN/LOGIN auth mechanisms.
        self.assertIn("Transports:", mox_conf)
        self.assertIn("\tsmtp2go:", mox_conf)
        self.assertIn("\t\tSubmission:", mox_conf)
        self.assertIn("\t\t\tHost: mail.smtp2go.com", mox_conf)
        self.assertIn("\t\t\tPort: 587", mox_conf)
        self.assertIn("\t\t\tAuth:", mox_conf)
        self.assertIn("\t\t\t\tUsername: __SMTP2GO_USERNAME__", mox_conf)
        self.assertIn("\t\t\t\tPassword: __SMTP2GO_PASSWORD__", mox_conf)
        self.assertIn("\t\t\t\tMechanisms:", mox_conf)
        self.assertIn("\t\t\t\t\t- PLAIN", mox_conf)
        self.assertIn("\t\t\t\t\t- LOGIN", mox_conf)

        # Global outbound route pointing to smtp2go while keeping local xinfra.ru domain.
        self.assertIn("Routes:", domains_conf)
        self.assertIn("\t\tTransport: smtp2go", domains_conf)
        self.assertIn("xinfra.ru:", domains_conf)

    def test_mox_routes_local_xinfra_ru_mail_via_loopback_listener(self) -> None:
        cm = load_doc(MOX_MANIFEST, "ConfigMap", "mox-config-templates")
        mox_conf: str = cm["data"]["mox.conf"]
        domains_conf: str = cm["data"]["domains.conf"]

        # Extract the Listeners.local section from mox.conf.
        local_listener_match = re.search(
            r"^\tlocal:\n((?:\t\t.*\n|\n)+)",
            mox_conf,
            flags=re.MULTILINE,
        )
        self.assertIsNotNone(local_listener_match, "mox.conf must define Listeners.local")
        assert local_listener_match is not None
        local_listener = local_listener_match.group(1)
        self.assertIn("\t\tIPs:\n\t\t\t- 127.0.0.1\n", local_listener)
        self.assertIn("\t\t\tEnabled: true\n", local_listener)
        self.assertIn("\t\t\tPort: 2526\n", local_listener)
        self.assertIn("\t\t\tNoSTARTTLS: true\n", local_listener)
        self.assertIn("\t\t\tFirstTimeSenderDelay: 0s\n", local_listener)
        self.assertNotIn("DNSBLs:", local_listener)

        # Port 2526 must remain pod-local and not be exposed on Services or container ports.
        for svc_name in ("mox", "mox-external"):
            svc = load_doc(MOX_MANIFEST, "Service", svc_name)
            svc_ports = {p["port"] for p in svc["spec"]["ports"]} | {
                p["targetPort"] for p in svc["spec"]["ports"]
            }
            self.assertNotIn(2526, svc_ports, f"loopback port 2526 exposed on Service/{svc_name}")

        dep = _mox_deployment()
        mox_container = next(
            c for c in dep["spec"]["template"]["spec"]["containers"] if c["name"] == "mox"
        )
        container_ports = {p["containerPort"] for p in mox_container["ports"]}
        self.assertNotIn(2526, container_ports, "loopback port 2526 exposed on container ports")

        # Transports.local must use Host: localhost (dns.ParseDomain rejects IP literals).
        transports_section = mox_conf.split("Transports:\n", maxsplit=1)[1]
        self.assertIn(
            "\tlocal:\n"
            "\t\tSMTP:\n"
            "\t\t\tHost: localhost\n"
            "\t\t\tPort: 2526\n"
            "\t\t\tNoSTARTTLS: true\n",
            transports_section,
        )
        self.assertIn("\tsmtp2go:\n", transports_section)

        # Routes must send ToDomain xinfra.ru to local strictly before fallback smtp2go.
        routes_section = domains_conf.split("Routes:\n", maxsplit=1)[1]
        local_route = "\t-\n\t\tToDomain:\n\t\t\t- xinfra.ru\n\t\tTransport: local\n"
        smtp2go_route = "\t-\n\t\tTransport: smtp2go"
        self.assertIn(local_route, routes_section)
        self.assertIn(smtp2go_route, routes_section)
        self.assertLess(
            routes_section.index(local_route),
            routes_section.index(smtp2go_route),
            "local xinfra.ru route must precede fallback smtp2go route",
        )

        # Both nikmosi@xinfra.ru and @xinfra.ru destinations must allow DKIM-verified local mail.
        expected_ruleset = (
            "\t\t\t\tMailbox: Inbox\n"
            "\t\t\t\tRulesets:\n"
            "\t\t\t\t\t-\n"
            "\t\t\t\t\t\tVerifiedDomain: xinfra.ru\n"
            "\t\t\t\t\t\tListAllowDomain: xinfra.ru\n"
            "\t\t\t\t\t\tMailbox: Inbox\n"
        )
        for dest in ("\t\t\tnikmosi@xinfra.ru:\n", "\t\t\t@xinfra.ru:\n"):
            self.assertIn(dest + expected_ruleset, domains_conf)

        # init-config must remain non-destructive for existing /mox/data/domains.conf.
        init_c = dep["spec"]["template"]["spec"]["initContainers"][0]
        self.assertIn("if [ ! -f /mox/data/domains.conf ]; then", init_c["command"][-1])

    def test_mox_init_config_preserves_shell_expansions_through_flux_postbuild(self) -> None:
        docs = render_kustomize(APPS_DIR)
        dep = next(
            d
            for d in docs
            if d.get("kind") == "Deployment" and d.get("metadata", {}).get("name") == "mox"
        )
        rendered = _simulate_flux_postbuild(yaml.safe_dump(dep), {"TIMEZONE": "UTC"})
        postbuild_dep = yaml.safe_load(rendered)
        pod_spec = postbuild_dep["spec"]["template"]["spec"]

        mox = next(c for c in pod_spec["containers"] if c["name"] == "mox")
        tz_env = next(e for e in mox["env"] if e["name"] == "TZ")
        self.assertEqual(tz_env["value"], "UTC")

        init_c = next(c for c in pod_spec["initContainers"] if c["name"] == "init-config")
        script = init_c["command"][-1]
        for expr in (
            "${line%%__SMTP2GO_USERNAME__*}",
            "${line#*__SMTP2GO_USERNAME__}",
            "${line%%__SMTP2GO_PASSWORD__*}",
            "${line#*__SMTP2GO_PASSWORD__}",
        ):
            self.assertIn(expr, script, f"postBuild erased shell expansion {expr}")

        # Run the rendered substitution loop with shell metacharacters.
        loop_start = script.index("{\n  while IFS= read -r line")
        loop_end = script.index("} < /templates/mox.conf > /mox/config/mox.conf") + 1
        loop_body = script[loop_start:loop_end]
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src = tmp / "mox.conf.tmpl"
            dst = tmp / "mox.conf"
            src.write_text(
                "\t\t\t\tUsername: __SMTP2GO_USERNAME__\n"
                "\t\t\t\tPassword: __SMTP2GO_PASSWORD__\n",
                encoding="utf-8",
            )
            env = {
                "SMTP2GO_USERNAME": "user/with&special|chars",
                "SMTP2GO_PASSWORD": r"pw\with&meta|chars",
            }
            proc = subprocess.run(
                ["/bin/sh", "-eu", "-c", f"{loop_body} < {src} > {dst}"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = dst.read_text(encoding="utf-8")
            self.assertIn("Username: user/with&special|chars", out)
            self.assertIn(r"Password: pw\with&meta|chars", out)


class MoxMailIngressRoutesTests(unittest.TestCase):
    def test_mox_webmail_and_admin_use_separate_ingress_routes(self) -> None:
        routes = [d for d in load_docs(MOX_MANIFEST) if d.get("kind") == "IngressRoute"]
        routes_by_name = {r["metadata"]["name"]: r for r in routes}
        self.assertEqual(set(routes_by_name), {"mox-webmail", "mox-admin"})

        webmail = routes_by_name["mox-webmail"]
        admin = routes_by_name["mox-admin"]

        # Shared API version, namespace, label, entrypoint, and wildcard TLS cert.
        for name, route, expected_host, expected_port in (
            ("mox-webmail", webmail, "mail.xinfra.ru", 8080),
            ("mox-admin", admin, "mail-admin.xinfra.ru", 8081),
        ):
            self.assertEqual(route["apiVersion"], "traefik.io/v1alpha1", name)
            self.assertEqual(route["metadata"]["namespace"], MOX_NAMESPACE, name)
            self.assertEqual(route["spec"]["entryPoints"], ["websecure"], name)
            self.assertEqual(route["spec"]["tls"]["secretName"], "wildcard-xinfra-ru-tls", name)

            rules = route["spec"]["routes"]
            self.assertEqual(len(rules), 1, name)
            self.assertEqual(rules[0]["kind"], "Rule", name)
            self.assertEqual(rules[0]["match"], f"Host(`{expected_host}`)", name)
            self.assertEqual(
                rules[0]["services"],
                [{"name": "mox", "port": expected_port}],
                name,
            )

        # Strict mTLS must be applied exclusively to mail-admin.xinfra.ru.
        self.assertNotIn("options", webmail["spec"]["tls"])
        self.assertEqual(
            admin["spec"]["tls"]["options"],
            {"name": "mtls-strict", "namespace": "networking"},
        )


if __name__ == "__main__":
    unittest.main()
