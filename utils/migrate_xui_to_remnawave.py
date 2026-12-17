from __future__ import annotations

import argparse
import json
import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_USERNAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class LegacyClient:
    source: str
    protocol: str
    email: str
    vless_uuid: str | None
    hysteria_password: str | None
    sub_id: str
    enabled: bool


@dataclass
class MergedUser:
    username: str
    vless_uuid: str | None = None
    hysteria_password: str | None = None
    legacy_sub_ids: list[str] = field(default_factory=list)
    enabled: bool = False
    sources: list[str] = field(default_factory=list)


class RemnawaveApi(Protocol):
    def list_users(self) -> list[dict[str, Any]]: ...
    def create_user(self, payload: dict[str, Any]) -> dict[str, Any]: ...


class RemnawaveClient:
    def __init__(self, panel_url: str, token: str) -> None:
        self._base = panel_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"{self._base}{path}",
            data=data,
            headers=self._headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode()
            parsed: dict[str, Any] = json.loads(raw) if raw else {}
            return parsed

    def list_users(self) -> list[dict[str, Any]]:
        resp = self._request("GET", "/api/users?size=1000&start=0")
        response_obj = resp.get("response", resp)
        users: list[dict[str, Any]] = response_obj.get("users", [])
        return users

    def create_user(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._request("POST", "/api/users", payload)
        user: dict[str, Any] = resp.get("response", resp)
        return user


def _sanitize_username(raw: str) -> str:
    cleaned = _USERNAME_CLEAN_RE.sub("_", raw.strip()).strip("_")
    return cleaned or "user"


def load_xui_clients(db_path: Path, source_tag: str) -> list[LegacyClient]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    clients: list[LegacyClient] = []
    try:
        cur = conn.cursor()
        for protocol, inbound_enable, settings_json in cur.execute(
            "SELECT protocol, enable, settings FROM inbounds"
        ):
            if not settings_json:
                continue
            settings = json.loads(settings_json)
            for c in settings.get("clients", []):
                email = str(c.get("email") or "").strip()
                if not email:
                    continue
                vless_uuid = str(c["id"]).strip() if protocol == "vless" and c.get("id") else None
                hy_pass = (
                    str(c["auth"]).strip() if protocol == "hysteria" and c.get("auth") else None
                )
                sub_id = str(c.get("subId") or "").strip()
                enabled = bool(inbound_enable) and bool(c.get("enable", True))
                clients.append(
                    LegacyClient(
                        source=source_tag,
                        protocol=str(protocol),
                        email=email,
                        vless_uuid=vless_uuid,
                        hysteria_password=hy_pass,
                        sub_id=sub_id,
                        enabled=enabled,
                    )
                )
    finally:
        conn.close()
    return clients


def merge_clients(clients: list[LegacyClient]) -> list[MergedUser]:
    # Process timeweb first so ollama.nikflora.ru UUIDs/passwords always take precedence.
    ordered = sorted(clients, key=lambda c: (0 if c.source == "timeweb" else 1, c.email))
    by_user: dict[str, MergedUser] = {}
    for client in ordered:
        username = _sanitize_username(client.email)
        user = by_user.get(username)
        if user is None:
            user = MergedUser(username=username)
            by_user[username] = user
        if client.vless_uuid and not user.vless_uuid:
            user.vless_uuid = client.vless_uuid
        if client.hysteria_password and not user.hysteria_password:
            user.hysteria_password = client.hysteria_password
        if client.sub_id and client.sub_id not in user.legacy_sub_ids:
            user.legacy_sub_ids.append(client.sub_id)
        if client.enabled:
            user.enabled = True
        if client.source not in user.sources:
            user.sources.append(client.source)
    return list(by_user.values())


def sync_users_to_remnawave(
    users: list[MergedUser],
    api_client: RemnawaveApi,
    squad_uuids: list[str],
    dry_run: bool,
) -> dict[str, str]:
    existing_by_name = {
        str(u["username"]): u for u in api_client.list_users() if u.get("username")
    }
    sub_map: dict[str, str] = {}

    for user in users:
        existing = existing_by_name.get(user.username)
        if existing is not None:
            short_uuid = str(existing.get("shortUuid") or "")
            if short_uuid:
                for sub_id in user.legacy_sub_ids:
                    sub_map[sub_id] = short_uuid
            continue

        if dry_run:
            continue

        payload: dict[str, Any] = {
            "username": user.username,
            "status": "ACTIVE" if user.enabled else "DISABLED",
            "expireAt": "2099-01-01T00:00:00.000Z",
            "activeInternalSquads": squad_uuids,
        }
        if user.vless_uuid:
            payload["vlessUuid"] = user.vless_uuid
        if user.hysteria_password:
            payload["trojanPassword"] = user.hysteria_password

        created = api_client.create_user(payload)
        short_uuid = str(created.get("shortUuid") or "")
        if short_uuid:
            for sub_id in user.legacy_sub_ids:
                sub_map[sub_id] = short_uuid

    return sub_map


def render_nginx_sub_map(sub_map: dict[str, str]) -> str:
    lines = ["map $sub_id $remna_short_uuid {", '    default "";']
    for sub_id in sorted(sub_map):
        short_uuid = sub_map[sub_id]
        if not _SAFE_TOKEN_RE.match(sub_id) or not _SAFE_TOKEN_RE.match(short_uuid):
            raise ValueError(f"Unsafe token in sub_map: {sub_id!r} -> {short_uuid!r}")
        lines.append(f'    "{sub_id}" "{short_uuid}";')
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate 3x-ui clients to Remnawave")
    parser.add_argument("--timeweb-db", type=Path, required=True)
    parser.add_argument("--finka-db", type=Path, required=False)
    parser.add_argument("--panel-url", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--squad-uuid", action="append", default=[])
    parser.add_argument("--out-map", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Actually create missing users")
    args = parser.parse_args()

    clients = load_xui_clients(args.timeweb_db, "timeweb")
    if args.finka_db:
        clients.extend(load_xui_clients(args.finka_db, "finka"))
    merged = merge_clients(clients)

    api = RemnawaveClient(args.panel_url, args.token)
    sub_map = sync_users_to_remnawave(
        merged,
        api,
        squad_uuids=args.squad_uuid,
        dry_run=not args.apply,
    )
    args.out_map.write_text(render_nginx_sub_map(sub_map), encoding="utf-8")
    mode = "APPLIED" if args.apply else "DRY-RUN"
    print(f"[{mode}] merged={len(merged)} mapped_sub_ids={len(sub_map)} -> {args.out_map}")


if __name__ == "__main__":
    main()
