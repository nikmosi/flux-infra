#!/usr/bin/env python3
"""Contract tests for Authelia authentication and OIDC hardening posture."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any

from manifest_test_helpers import load_doc

REPO_ROOT = Path(__file__).resolve().parent.parent
AUTHELIA_MANIFEST = REPO_ROOT / "clusters" / "my-cluster" / "releases" / "apps" / "authelia.yaml"

EXPECTED_GEMINI_SPARK_REDIRECT_URIS = [
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-${GOOGLE_ACCOUNT_ID}-mcp-homebox_xinfra_ru",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-${GOOGLE_ACCOUNT_ID}-mcp-forgejo_xinfra_ru",
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-${GOOGLE_ACCOUNT_ID}-mcp-grep_xinfra_ru",
]


# Clients whose upstream OIDC implementation does not support PKCE S256.
PKCE_EXEMPT_CLIENT_IDS = {
    "PKNtTDqi5REDQYuUiIMScLAtQNnCeDTMglxhU04I",  # zot v2.1.24 does not send code_challenge
}


def _authelia_config() -> dict[str, Any]:
    release = load_doc(AUTHELIA_MANIFEST, "HelmRelease", "authelia")
    return release["spec"]["values"]["configMap"]


class AutheliaSecurityTests(unittest.TestCase):
    def test_gemini_spark_short_access_token_and_exact_redirect_uris(self) -> None:
        cfg = _authelia_config()
        oidc = cfg["identity_providers"]["oidc"]
        custom_lifespan = oidc["lifespans"]["custom"]["gemini_spark"]
        self.assertEqual(custom_lifespan["access_token"], "1 hour")

        clients = {c["client_id"]: c for c in oidc["clients"]}
        gemini = clients["gemini-spark"]
        self.assertEqual(gemini["redirect_uris"], EXPECTED_GEMINI_SPARK_REDIRECT_URIS)

    def test_pgadmin_requires_two_factor(self) -> None:
        cfg = _authelia_config()
        rules = cfg["access_control"]["rules"]
        pgadmin_rules = [r for r in rules if "pgadmin.xinfra.ru" in r.get("domain", [])]
        self.assertTrue(pgadmin_rules, "expected an explicit access rule for pgadmin.xinfra.ru")
        for rule in pgadmin_rules:
            self.assertEqual(rule["policy"], "two_factor")

    def test_oidc_clients_require_pkce_s256(self) -> None:
        cfg = _authelia_config()
        clients = cfg["identity_providers"]["oidc"]["clients"]
        manifest_text = AUTHELIA_MANIFEST.read_text(encoding="utf-8")
        for client in clients:
            client_id = client["client_id"]
            with self.subTest(client_id=client_id):
                if client_id in PKCE_EXEMPT_CLIENT_IDS:
                    self.assertFalse(
                        client.get("require_pkce", False),
                        f"Exempt OIDC client {client_id!r} should have require_pkce: false",
                    )
                    self.assertIn(
                        "Exception: project-zot/zot",
                        manifest_text,
                        "PKCE exception for zot must be documented in authelia.yaml",
                    )
                    continue
                self.assertTrue(
                    client.get("require_pkce"),
                    f"OIDC client {client_id!r} must set require_pkce: true",
                )
                self.assertEqual(
                    client.get("pkce_challenge_method"),
                    "S256",
                    f"OIDC client {client_id!r} must set pkce_challenge_method: S256",
                )

    def test_password_reset_disabled_without_smtp(self) -> None:
        cfg = _authelia_config()
        smtp_enabled = cfg["notifier"]["smtp"]["enabled"]
        reset_disabled = cfg["authentication_backend"]["password_reset"]["disable"]
        if not smtp_enabled:
            self.assertTrue(
                reset_disabled,
                "password_reset.disable must be true while SMTP notifier is disabled",
            )


if __name__ == "__main__":
    unittest.main()
