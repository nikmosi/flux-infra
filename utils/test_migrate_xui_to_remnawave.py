from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

from migrate_xui_to_remnawave import (
    LegacyClient,
    load_xui_clients,
    merge_clients,
    render_nginx_sub_map,
    sync_users_to_remnawave,
)


def _create_xui_db(path: Path, inbounds: list[tuple[str, int, dict[str, Any]]]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE inbounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            protocol TEXT,
            enable INTEGER,
            settings TEXT
        )
        """
    )
    for proto, enable, settings in inbounds:
        conn.execute(
            "INSERT INTO inbounds (protocol, enable, settings) VALUES (?, ?, ?)",
            (proto, enable, json.dumps(settings)),
        )
    conn.commit()
    conn.close()


class _FakeRemnawaveClient:
    def __init__(self, existing: list[dict[str, Any]] | None = None) -> None:
        self.existing: list[dict[str, Any]] = list(existing or [])
        self.created: list[dict[str, Any]] = []

    def list_users(self) -> list[dict[str, Any]]:
        return list(self.existing)

    def create_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created.append(payload)
        short_uuid = f"short_{payload['username']}"
        record = {
            "username": payload["username"],
            "vlessUuid": payload.get("vlessUuid"),
            "shortUuid": short_uuid,
        }
        self.existing.append(record)
        return record


class MigrateXuiTests(unittest.TestCase):
    def test_load_and_merge_preserves_uuid_and_hysteria_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nl_db = Path(tmp) / "nl.db"
            fi_db = Path(tmp) / "fi.db"

            _create_xui_db(
                nl_db,
                [
                    (
                        "vless",
                        1,
                        {
                            "clients": [
                                {
                                    "id": "11111111-1111-1111-1111-111111111111",
                                    "email": "alice",
                                    "subId": "sub_alice_1",
                                    "enable": True,
                                },
                                {
                                    "id": "22222222-2222-2222-2222-222222222222",
                                    "email": "bob",
                                    "subId": "sub_bob_1",
                                    "enable": False,
                                },
                            ]
                        },
                    ),
                    (
                        "hysteria",
                        1,
                        {
                            "clients": [
                                {
                                    "auth": "hy2-pass-alice",
                                    "email": "alice",
                                    "subId": "sub_alice_1",
                                    "enable": True,
                                }
                            ]
                        },
                    ),
                ],
            )
            _create_xui_db(
                fi_db,
                [
                    (
                        "vless",
                        1,
                        {
                            "clients": [
                                {
                                    "id": "33333333-3333-3333-3333-333333333333",
                                    "email": "alice",
                                    "subId": "sub_alice_fi",
                                    "enable": True,
                                },
                                {
                                    "id": "44444444-4444-4444-4444-444444444444",
                                    "email": "carol",
                                    "subId": "",
                                    "enable": True,
                                },
                            ]
                        },
                    )
                ],
            )

            nl_clients = load_xui_clients(nl_db, "timeweb")
            fi_clients = load_xui_clients(fi_db, "finka")
            merged = {u.username: u for u in merge_clients(nl_clients + fi_clients)}

            self.assertEqual(set(merged.keys()), {"alice", "bob", "carol"})
            # Timeweb UUID wins for alice so ollama.nikflora.ru raw links stay intact
            self.assertEqual(merged["alice"].vless_uuid, "11111111-1111-1111-1111-111111111111")
            self.assertEqual(merged["alice"].hysteria_password, "hy2-pass-alice")
            self.assertIn("sub_alice_1", merged["alice"].legacy_sub_ids)
            self.assertIn("sub_alice_fi", merged["alice"].legacy_sub_ids)
            self.assertTrue(merged["alice"].enabled)
            self.assertFalse(merged["bob"].enabled)
            self.assertEqual(merged["carol"].legacy_sub_ids, [])

    def test_sync_is_idempotent_and_respects_dry_run(self) -> None:
        clients = [
            LegacyClient(
                source="timeweb",
                protocol="vless",
                email="alice",
                vless_uuid="11111111-1111-1111-1111-111111111111",
                hysteria_password=None,
                sub_id="sub_alice",
                enabled=True,
            ),
            LegacyClient(
                source="timeweb",
                protocol="vless",
                email="dave",
                vless_uuid="55555555-5555-5555-5555-555555555555",
                hysteria_password=None,
                sub_id="sub_dave",
                enabled=True,
            ),
        ]
        merged = merge_clients(clients)
        api = _FakeRemnawaveClient(
            existing=[
                {
                    "username": "alice",
                    "vlessUuid": "11111111-1111-1111-1111-111111111111",
                    "shortUuid": "existing_alice_short",
                }
            ]
        )

        # Dry-run makes zero create calls
        dry_map = sync_users_to_remnawave(merged, api, ["squad-1"], dry_run=True)
        self.assertEqual(api.created, [])
        self.assertEqual(dry_map["sub_alice"], "existing_alice_short")

        # Apply creates only missing user (dave) and preserves exact vlessUuid
        applied_map = sync_users_to_remnawave(merged, api, ["squad-1"], dry_run=False)
        self.assertEqual(len(api.created), 1)
        self.assertEqual(api.created[0]["username"], "dave")
        self.assertEqual(api.created[0]["vlessUuid"], "55555555-5555-5555-5555-555555555555")
        self.assertEqual(api.created[0]["activeInternalSquads"], ["squad-1"])
        self.assertEqual(
            applied_map,
            {"sub_alice": "existing_alice_short", "sub_dave": "short_dave"},
        )

    def test_render_nginx_sub_map_maps_known_and_defaults_empty(self) -> None:
        rendered = render_nginx_sub_map({"sub_a": "short_a", "sub_b": "short_b"})
        self.assertIn("map $sub_id $remna_short_uuid {", rendered)
        self.assertIn('    default "";', rendered)
        self.assertIn('    "sub_a" "short_a";', rendered)
        self.assertIn('    "sub_b" "short_b";', rendered)

        with self.assertRaises(ValueError):
            render_nginx_sub_map({"bad;inject": "short_x"})


if __name__ == "__main__":
    unittest.main()
