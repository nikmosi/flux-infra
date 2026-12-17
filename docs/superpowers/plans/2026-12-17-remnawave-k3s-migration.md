# Remnawave Migration to Home k3s Cluster Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Migrate VPN user management and subscription distribution from standalone `3x-ui` on `vpn-timeweb` and `vpn-finka` to a Flux-managed Remnawave stack in the home k3s cluster without breaking existing `ollama.nikflora.ru` configs or subscriptions.

**Architecture:** Deploy Remnawave (`remnawave/backend`, `remnawave/subscription-page`, `valkey`) in k3s namespace `networking` backed by existing CNPG `lab-postgres`, Traefik (`wildcard-xinfra-ru-tls`), and Authelia ForwardAuth (`japan.xinfra.ru` protected, `ttv.xinfra.ru` public). Replace `3x-ui` with Docker `remnanode` (`network_mode: host`) on `vpn-finka` first (`nextcloud.nikflora.ru`), then on `vpn-timeweb` (`ollama.nikflora.ru`) with a 1-to-1 Xray Config Profile, UUID-preserving user import, and a `:2096` Nginx reverse proxy for legacy subscription URLs.

**Tech Stack:** Kubernetes (k3s), Flux CD, Kustomize, SOPS (age), CloudNativePG, Traefik, Authelia, Remnawave (`backend`, `subscription-page`, `node`), Valkey, Docker Compose, Nginx, `acme.sh`, Python 3 + `pytest` (`uv`).

**Spec:** `docs/superpowers/specs/2026-12-17-remnawave-k3s-migration-design.md`

## Global Constraints

- Domains: `japan.xinfra.ru` (panel), `ttv.xinfra.ru` (subscriptions), `ollama.nikflora.ru` (`vpn-timeweb`, `72.56.97.194`), `nextcloud.nikflora.ru` (`vpn-finka`, `31.76.77.41`).
- Home static WAN IP: `37.192.4.54`; VPS control port `2222/tcp` restricted strictly to `37.192.4.54/32`.
- `japan.xinfra.ru` MUST use Traefik middleware `security-forwardauth-authelia@kubernetescrd`; `ttv.xinfra.ru` MUST NOT use Authelia.
- `remnawave` pod MUST connect directly to VPS nodes (no `HTTP_PROXY` through `networking/xray`).
- `ollama.nikflora.ru` MUST preserve 1-to-1 `VLESS + XHTTP + TLS (:443/tcp)`, `Hysteria2 + finalmask salamander (:443/udp)`, existing client UUIDs/passwords, and legacy subscription URLs (`:2096/fowammlaega/<subId>`).
- Never commit plaintext secrets, API tokens, salamander passwords, or `x-ui.db` dumps to Git; all k8s secrets use SOPS (`.sops.yaml`).
- Keep `x-ui.service` and `/etc/x-ui/x-ui.db` intact (stopped/disabled, never purged) on both VPS nodes for 5-second rollback.

## Review Focus

1. **Duplicate / split clients across inbounds or servers:** A user present in both `vless` and `hysteria` inbounds (or on both `vpn-timeweb` and `vpn-finka`) must merge into one Remnawave user preserving their exact `vlessUuid` and Hysteria2 password instead of failing with a duplicate-username error (tested in Task 6).
2. **Legacy subscription `User-Agent` forwarding & unknown `subId`:** If `:2096` strips `User-Agent` or redirects instead of proxying, VPN apps (Happ/v2rayN/Hiddify) receive HTML instead of configs; unknown `subId` must return `404`, not proxy to the root page (tested in Task 6 & Task 8).
3. **Remnawave v3 env var naming (`APP_SECRET` vs `JWT_AUTH_SECRET`) and internal sub-page routing:** `remnawave-subscription-page` must talk to `http://remnawave.networking.svc.cluster.local:3000` internally so Authelia on `japan.xinfra.ru` never intercepts subscription fetches (verified in Task 4).
4. **Operator self-lockout during `vpn-timeweb` cutover:** Stopping `x-ui` on `vpn-timeweb` drops the operator's active tunnel unless they switch to `vpn-finka` (`nextcloud.nikflora.ru`) first (enforced as explicit gate in Task 7).
5. **Certificate renewal without manual reload:** If `acme.sh` renews certs on either VPS without restarting `remnanode` (and `sub-proxy` on `vpn-timeweb`), TLS expires after 90 days despite valid files on disk (verified in Task 5 & Task 7).

---

## File Structure

- Modify: `clusters/my-cluster/releases/apps/cnpg-databases.yaml` — add `lab-postgres-role-remnawave` and `lab-postgres-db-remnawave`.
- Create: `clusters/my-cluster/secrets/remnawave-db-user.enc.yaml` — SOPS-encrypted CNPG role password in `database` namespace.
- Create: `clusters/my-cluster/secrets/remnawave.enc.yaml` — SOPS-encrypted `remnawave` backend secrets (`DATABASE_URL`, `APP_SECRET`, `METRICS_PASS`, `WEBHOOK_SECRET_HEADER`) in `networking` namespace.
- Create: `clusters/my-cluster/secrets/remnawave-sub-page.enc.yaml` — SOPS-encrypted `REMNAWAVE_API_TOKEN` in `networking` namespace.
- Create: `clusters/my-cluster/releases/apps/remnawave.yaml` — Valkey, Remnawave backend, Subscription Page, Services, Ingresses (`japan.xinfra.ru`, `ttv.xinfra.ru`), and `ServiceMonitor`.
- Modify: `clusters/my-cluster/releases/apps/kustomization.yaml` — register `remnawave.yaml`.
- Create: `utils/migrate_xui_to_remnawave.py` — read-only `x-ui.db` parser, idempotent Remnawave API importer, and Nginx `subId -> shortUuid` map generator.
- Create: `utils/test_migrate_xui_to_remnawave.py` — pytest suite covering deduplication, UUID preservation, dry-run/idempotency, and Nginx map rendering.
- Remote VPS (`/opt/remnanode/` on `vpn-finka` & `vpn-timeweb`): `docker-compose.yml` (+ `sub-proxy/nginx.conf` & `sub-proxy/sub-map.conf` on `vpn-timeweb`).

---

### Task 1: DNS Provisioning (Timeweb + Cloudflare)

**Files:**
- None (external DNS APIs: Timeweb Cloud for `nikflora.ru`, Cloudflare for `xinfra.ru`)

**Interfaces:**
- Produces: Resolvable DNS `A` records `nextcloud.nikflora.ru -> 31.76.77.41`, `japan.xinfra.ru -> 37.192.4.54`, `ttv.xinfra.ru -> 37.192.4.54`.

- [ ] **Step 1: Create `nextcloud.nikflora.ru` subdomain and `A` record in Timeweb**

Use the Timeweb Cloud API (`/api/v1/domains/nikflora.ru/subdomains` and `/api/v1/domains/nextcloud.nikflora.ru/dns-records`) to add `A -> 31.76.77.41`. Do not write the API token to disk.

- [ ] **Step 2: Create `japan.xinfra.ru` and `ttv.xinfra.ru` `A` records in Cloudflare**

Create `A` records pointing to `37.192.4.54` (DNS-only / grey cloud so Traefik handles `wildcard-xinfra-ru-tls` directly, matching existing `*.xinfra.ru` apps).

- [ ] **Step 3: Verify DNS propagation**

Run:
```bash
for h in nextcloud.nikflora.ru ollama.nikflora.ru japan.xinfra.ru ttv.xinfra.ru; do
  echo "$h -> $(dig +short "$h" @1.1.1.1)"
done
```
Expected:
- `nextcloud.nikflora.ru -> 31.76.77.41`
- `ollama.nikflora.ru -> 72.56.97.194`
- `japan.xinfra.ru -> 37.192.4.54`
- `ttv.xinfra.ru -> 37.192.4.54`

---

### Task 2: Database Role, Database & SOPS Secrets in k3s

**Files:**
- Modify: `clusters/my-cluster/releases/apps/cnpg-databases.yaml:95-168`
- Create: `clusters/my-cluster/secrets/remnawave-db-user.enc.yaml`
- Create: `clusters/my-cluster/secrets/remnawave.enc.yaml`

**Interfaces:**
- Produces: PostgreSQL database `remnawave` owned by role `remnawave` on `lab-postgres-rw.database.svc.cluster.local:5432`; k8s Secret `remnawave` in namespace `networking` containing `DATABASE_URL`, `APP_SECRET`, `METRICS_PASS`, `WEBHOOK_SECRET_HEADER`.

- [ ] **Step 1: Add `remnawave` DatabaseRole and Database to `cnpg-databases.yaml`**

Add `lab-postgres-role-remnawave` (`name: remnawave`, `login: true`, `passwordSecret.name: remnawave-db-user`) and `lab-postgres-db-remnawave` (`name: remnawave`, `owner: remnawave`) matching the existing entries in `clusters/my-cluster/releases/apps/cnpg-databases.yaml`.

- [ ] **Step 2: Generate secrets and encrypt with SOPS**

Generate strong random hex secrets (`openssl rand -hex 32` for DB password, `METRICS_PASS`, `WEBHOOK_SECRET_HEADER`; `openssl rand -hex 64` for `APP_SECRET`). Create and encrypt with `sops -e`:
- `clusters/my-cluster/secrets/remnawave-db-user.enc.yaml` (`namespace: database`, `stringData: {username: remnawave, password: <db_pass>}`).
- `clusters/my-cluster/secrets/remnawave.enc.yaml` (`namespace: networking`, `stringData: {DATABASE_URL: "postgresql://remnawave:<db_pass>@lab-postgres-rw.database.svc.cluster.local:5432/remnawave", APP_SECRET: "<app_secret>", METRICS_PASS: "<metrics_pass>", WEBHOOK_SECRET_HEADER: "<webhook_secret>"}`).

- [ ] **Step 3: Validate manifests and verify no plaintext secrets**

Run: `cd ~/git-repos/flux && rg -l "sops:" clusters/my-cluster/secrets/remnawave*.enc.yaml && kubectl kustomize clusters/my-cluster/releases/apps > /dev/null`
Expected: both `.enc.yaml` files contain SOPS metadata and kustomize exits 0.

- [ ] **Step 4: Commit and push**

```bash
git -C ~/git-repos/flux add clusters/my-cluster/releases/apps/cnpg-databases.yaml clusters/my-cluster/secrets/remnawave-db-user.enc.yaml clusters/my-cluster/secrets/remnawave.enc.yaml
git -C ~/git-repos/flux commit -m "feat(flux): add remnawave cnpg database and sops secrets"
git -C ~/git-repos/flux push
```

- [ ] **Step 5: Verify CNPG database reconciliation**

Run: `flux reconcile kustomization secrets --with-source && flux reconcile kustomization apps --with-source && kubectl -n database get database lab-postgres-db-remnawave`
Expected: `lab-postgres-db-remnawave` reports `Applied: true`.

---

### Task 3: Remnawave Core Stack in k3s (`Valkey` + `remnawave` + Authelia Ingress)

**Files:**
- Create: `clusters/my-cluster/releases/apps/remnawave.yaml`
- Modify: `clusters/my-cluster/releases/apps/kustomization.yaml:40-49`

**Interfaces:**
- Consumes: `remnawave` Secret (`networking`), `lab-postgres-rw.database.svc.cluster.local:5432/remnawave`, `wildcard-xinfra-ru-tls`, `security-forwardauth-authelia@kubernetescrd`.
- Produces: Cluster-internal service `http://remnawave.networking.svc.cluster.local:3000`, public Authelia-protected panel `https://japan.xinfra.ru`, Prometheus metrics on `remnawave:3001/metrics`.

- [ ] **Step 1: Create `clusters/my-cluster/releases/apps/remnawave.yaml`**

Define in namespace `networking`:
- `Deployment` + `Service` `remnawave-valkey` (`valkey/valkey:8-alpine`, port `6379`, args `--save "" --appendonly no`, `resources` requests `20m/64Mi` limits `200m/256Mi`).
- `Deployment` + `Service` `remnawave` (`remnawave/backend:latest` pinned to current stable release tag checked from Docker Hub/GHCR at execution time, ports `3000` and `3001`, `env`: `APP_PORT=3000`, `METRICS_PORT=3001`, `API_INSTANCES=1`, `REDIS_HOST=remnawave-valkey`, `REDIS_PORT=6379`, `PANEL_DOMAIN=japan.xinfra.ru`, `FRONT_END_DOMAIN=japan.xinfra.ru`, `SUB_PUBLIC_DOMAIN=ttv.xinfra.ru`, `envFrom: [{secretRef: {name: remnawave}}]`, readiness/liveness probes on `:3000`). Ensure no `HTTP_PROXY` / `HTTPS_PROXY` env vars are set.
- `Ingress` `remnawave-panel` (`host: japan.xinfra.ru`, `tls: [{secretName: wildcard-xinfra-ru-tls, hosts: [japan.xinfra.ru]}]`, annotation `traefik.ingress.kubernetes.io/router.middlewares: security-forwardauth-authelia@kubernetescrd`, backend `remnawave:3000`).
- `ServiceMonitor` `remnawave` scraping port `metrics` (`3001`) at `/metrics` with basicAuth referencing `remnawave` secret (`METRICS_PASS`).

- [ ] **Step 2: Register `remnawave.yaml` in `clusters/my-cluster/releases/apps/kustomization.yaml`**

Add `- remnawave.yaml` in alphabetical order.

- [ ] **Step 3: Validate Kustomize build and commit**

Run: `kubectl kustomize ~/git-repos/flux/clusters/my-cluster/releases/apps > /dev/null`
Expected: exit 0.

```bash
git -C ~/git-repos/flux add clusters/my-cluster/releases/apps/remnawave.yaml clusters/my-cluster/releases/apps/kustomization.yaml
git -C ~/git-repos/flux commit -m "feat(flux): deploy remnawave panel and valkey in networking"
git -C ~/git-repos/flux push
```

- [ ] **Step 4: Verify pods, Authelia protection, and initial admin setup**

Run:
```bash
flux reconcile kustomization apps --with-source
kubectl -n networking rollout status deploy/remnawave-valkey deploy/remnawave --timeout=180s
curl -sI https://japan.xinfra.ru | head -n 10
```
Expected: both Deployments `successfully rolled out`; unauthenticated `curl https://japan.xinfra.ru` returns `302` redirecting to `https://auth.xinfra.ru/...`. Open `https://japan.xinfra.ru` in browser, authenticate via Authelia, and create the initial Remnawave admin account.

---

### Task 4: Remnawave Subscription Page (`ttv.xinfra.ru`)

**Files:**
- Create: `clusters/my-cluster/secrets/remnawave-sub-page.enc.yaml`
- Modify: `clusters/my-cluster/releases/apps/remnawave.yaml`

**Interfaces:**
- Consumes: `http://remnawave.networking.svc.cluster.local:3000`, Remnawave API token created in `japan.xinfra.ru`.
- Produces: Public unauthenticated subscription endpoint `https://ttv.xinfra.ru/<shortUuid>`.

- [ ] **Step 1: Create Remnawave API token and encrypt in SOPS**

In `https://japan.xinfra.ru` (`Settings -> API Tokens`), generate an API token for `subscription-page`. Encrypt `clusters/my-cluster/secrets/remnawave-sub-page.enc.yaml` (`namespace: networking`, `stringData: {REMNAWAVE_API_TOKEN: "<token>"}`) with `sops -e`.

- [ ] **Step 2: Add `remnawave-subscription-page` Deployment, Service, and public Ingress to `remnawave.yaml`**

Append to `clusters/my-cluster/releases/apps/remnawave.yaml`:
- `Deployment` + `Service` `remnawave-subscription-page` (`remnawave/subscription-page:<pinned-tag>`, port `3010`, `env`: `APP_PORT=3010`, `REMNAWAVE_PANEL_URL=http://remnawave.networking.svc.cluster.local:3000`, `envFrom: [{secretRef: {name: remnawave-sub-page}}]`).
- `Ingress` `remnawave-sub-page` (`host: ttv.xinfra.ru`, `tls: [{secretName: wildcard-xinfra-ru-tls, hosts: [ttv.xinfra.ru]}]`, **no Authelia middleware**, backend `remnawave-subscription-page:3010`).

- [ ] **Step 3: Validate, commit, push, and verify public access**

Run:
```bash
kubectl kustomize ~/git-repos/flux/clusters/my-cluster/releases/apps > /dev/null
git -C ~/git-repos/flux add clusters/my-cluster/secrets/remnawave-sub-page.enc.yaml clusters/my-cluster/releases/apps/remnawave.yaml
git -C ~/git-repos/flux commit -m "feat(flux): expose remnawave subscription page on ttv.xinfra.ru"
git -C ~/git-repos/flux push
flux reconcile kustomization secrets --with-source && flux reconcile kustomization apps --with-source
kubectl -n networking rollout status deploy/remnawave-subscription-page --timeout=120s
curl -sI https://ttv.xinfra.ru/nonexistent-test | head -n 5
```
Expected: rollout succeeds; `curl` returns HTTP `404` or `400` directly from `remnawave-subscription-page` with valid TLS (NOT `302` to `auth.xinfra.ru`).

---

### Task 5: Pilot Migration on `vpn-finka` (`nextcloud.nikflora.ru`)

**Files:**
- Remote VPS `vpn-finka`: `/opt/remnanode/docker-compose.yml`, `/root/cert/nextcloud.nikflora.ru/{fullchain,privkey}.pem`

**Interfaces:**
- Consumes: `nextcloud.nikflora.ru -> 31.76.77.41` (Task 1), `japan.xinfra.ru` (Task 3), `ttv.xinfra.ru` (Task 4).
- Produces: Verified live `vpn-finka` Remnawave node serving VLESS XHTTP (`:443/tcp`) and Hysteria2 salamander (`:443/udp`) for `nextcloud.nikflora.ru` — ready to serve as the operator's safe tunnel during Task 7.

- [ ] **Step 1: Issue TLS certificate for `nextcloud.nikflora.ru` on `vpn-finka`**

On `vpn-finka`, issue via `/root/.acme.sh/acme.sh` (standalone `:80` or DNS-01) and install to `/root/cert/nextcloud.nikflora.ru/fullchain.pem` and `/root/cert/nextcloud.nikflora.ru/privkey.pem` with `--reloadcmd "docker restart remnanode"`. Verify with `openssl x509 -in /root/cert/nextcloud.nikflora.ru/fullchain.pem -noout -subject -dates`.

- [ ] **Step 2: Configure firewall on `vpn-finka`**

Restrict `2222/tcp` strictly to `37.192.4.54/32`; allow `22/tcp`, `80/tcp`, `443/tcp`, `443/udp` (and keep existing RustDesk ports `21115-21119/tcp`, `21116/udp` untouched).

- [ ] **Step 3: Configure `finka-fi` Config Profile, Hosts, and Node in Remnawave**

In `https://japan.xinfra.ru`:
- Create Config Profile `finka-fi` with two inbounds:
  - `VLESS + XHTTP + TLS` (`:443/tcp`, `serverName: nextcloud.nikflora.ru`, `alpn: ["h2", "http/1.1"]`, `/certs/fullchain.pem`, `/certs/privkey.pem`).
  - `Hysteria2 + TLS + finalmask (salamander)` (`:443/udp`, `serverName: nextcloud.nikflora.ru`, `alpn: ["h3"]`, `/certs/fullchain.pem`, `/certs/privkey.pem`).
- Create Node `vpn-finka` (`address: 31.76.77.41`, `port: 2222`, profile `finka-fi`) and copy the generated `SSL_CERT`.
- Create Remnawave Hosts for `nextcloud.nikflora.ru` (VLESS XHTTP and Hysteria2) and Internal Squad `All Nodes`.

- [ ] **Step 4: Deploy `/opt/remnanode/docker-compose.yml` and switch `vpn-finka`**

Write `/opt/remnanode/docker-compose.yml` (`remnawave/node:latest`, `network_mode: host`, `restart: unless-stopped`, `APP_PORT=2222`, `SSL_CERT=...`, volume `/root/cert/nextcloud.nikflora.ru:/certs:ro`), then run:
```bash
sudo systemctl stop x-ui && sudo systemctl disable x-ui
cd /opt/remnanode && sudo docker compose up -d
```

- [ ] **Step 5: Verify `vpn-finka` end-to-end**

Verify in `https://japan.xinfra.ru` that `vpn-finka` is `Connected` (Xray running). Create a test user in `All Nodes`, fetch `https://ttv.xinfra.ru/<shortUuid>`, and verify both **VLESS XHTTP** and **Hysteria2** connections to `nextcloud.nikflora.ru:443` pass traffic (`curl https://ifconfig.me` returns `31.76.77.41`).

---

### Task 6: Migration & Legacy Proxy Generator Script (`utils/migrate_xui_to_remnawave.py`)

**Files:**
- Create: `utils/test_migrate_xui_to_remnawave.py`
- Create: `utils/migrate_xui_to_remnawave.py`

**Interfaces:**
- Produces:
  - `load_xui_clients(db_path: Path, source_tag: str) -> list[LegacyClient]`
  - `merge_clients(clients: list[LegacyClient]) -> list[MergedUser]`
  - `sync_users_to_remnawave(users: list[MergedUser], api_client: RemnawaveClient, squad_uuids: list[str], dry_run: bool) -> dict[str, str]` (returns `legacy_sub_id -> remnawave_short_uuid`)
  - `render_nginx_sub_map(sub_map: dict[str, str]) -> str`
  - CLI entrypoint `uv run python utils/migrate_xui_to_remnawave.py --timeweb-db ... --finka-db ... --panel-url ... --token ... --squad-uuid ... --out-map ... [--apply]`

- [ ] **Step 1: Write failing tests in `utils/test_migrate_xui_to_remnawave.py`**

Write pytest tests asserting:
1. `test_load_and_merge_preserves_uuid_and_hysteria_password`: loads synthetic SQLite `x-ui.db` containing both `vless` (with `id`, `email`, `subId`) and `hysteria` (with `auth`, `email`, `subId`) inbounds, merges same user across inbounds/servers without duplicates, preserves exact `vless_uuid` and `hysteria_password`, and keeps `legacy_sub_id`.
2. `test_sync_is_idempotent_and_respects_dry_run`: with a mocked `RemnawaveClient`, `dry_run=True` makes zero POST calls; `dry_run=False` creates missing users with exact `vlessUuid` and skips already-existing users while still recording their `shortUuid` in the returned map.
3. `test_render_nginx_sub_map_maps_known_and_defaults_empty`: renders an Nginx `map $sub_id $remna_short_uuid { default ""; "<subId>" "<shortUuid>"; }` block so unknown `subId` values match `""` and trigger `return 404;`, and rejects invalid characters in `subId`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd ~/git-repos/flux/utils && uv run pytest test_migrate_xui_to_remnawave.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'migrate_xui_to_remnawave'`).

- [ ] **Step 3: Implement `utils/migrate_xui_to_remnawave.py`**

Implement `LegacyClient`, `MergedUser`, `load_xui_clients`, `merge_clients`, `RemnawaveClient` (using `urllib.request` with `Authorization: Bearer <token>`), `sync_users_to_remnawave`, `render_nginx_sub_map`, and `argparse` CLI (`--apply` defaults to dry-run).

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd ~/git-repos/flux/utils && uv run pytest test_migrate_xui_to_remnawave.py -v`
Expected: all 3 tests PASS.

- [ ] **Step 5: Commit**

```bash
git -C ~/git-repos/flux add utils/migrate_xui_to_remnawave.py utils/test_migrate_xui_to_remnawave.py
git -C ~/git-repos/flux commit -m "feat(utils): add x-ui to remnawave migration and sub-map generator"
```

---

### Task 7: Operator Tunnel Switch, User Import & `vpn-timeweb` Cutover

**Files:**
- Remote VPS `vpn-timeweb`: `/opt/remnanode/docker-compose.yml`, `/opt/remnanode/sub-proxy/nginx.conf`, `/opt/remnanode/sub-proxy/sub-map.conf`

**Interfaces:**
- Consumes: Verified `vpn-finka` (`nextcloud.nikflora.ru`, Task 5), `utils/migrate_xui_to_remnawave.py` (Task 6).
- Produces: Live `vpn-timeweb` Remnawave node (`ollama.nikflora.ru:443`) + legacy `:2096` subscription proxy.

- [ ] **Step 1: Operator switches active VPN tunnel to `vpn-finka` (`nextcloud.nikflora.ru`)**

Confirm with the operator that their active tunnel is now routed via `nextcloud.nikflora.ru` (`31.76.77.41`) before touching `vpn-timeweb`.

- [ ] **Step 2: Export read-only `x-ui.db` snapshots to scratch and run migration script**

Copy `/etc/x-ui/x-ui.db` from both VPS nodes into `/tmp/xui-migrate/` (chmod `600`, deleted after Task 7). Run `migrate_xui_to_remnawave.py` first without `--apply` (verify user count: 19+3 NL, 6+6 FI, zero UUID mismatches), then with `--apply` to import all users and generate `/tmp/xui-migrate/sub-map.conf`.

- [ ] **Step 3: Configure `timeweb-nl` Config Profile, Hosts, and Node in Remnawave**

In `https://japan.xinfra.ru`:
- Create Config Profile `timeweb-nl` copying **exact** `xhttpSettings` (`path: "/"`, `mode: "auto"`, `xPaddingBytes: "100-1000"`, `xPaddingObfsMode: true`) and **exact** `finalmask.udp[0].settings.password` (salamander) from `vpn-timeweb`'s `x-ui.db`, with `serverName: ollama.nikflora.ru` and `/certs/{fullchain,privkey}.pem`.
- Create Node `vpn-timeweb` (`address: 72.56.97.194`, `port: 2222`, profile `timeweb-nl`) and copy `SSL_CERT`.
- Add Remnawave Hosts for `ollama.nikflora.ru` (VLESS XHTTP + Hysteria2) to `All Nodes`.

- [ ] **Step 4: Prepare `/opt/remnanode/` (`remnanode` + `sub-proxy` on `:2096`) and firewall on `vpn-timeweb`**

On `vpn-timeweb`:
- Restrict `2222/tcp` strictly to `37.192.4.54/32`; allow `22/tcp`, `80/tcp`, `443/tcp`, `443/udp`, `2096/tcp`.
- Upload `sub-map.conf` and create `nginx.conf` listening on `2096 ssl` using `/certs/{fullchain,privkey}.pem`:
  - Matches `location ~ ^/fowammlaega/([^/]+)$`, looks up `$remna_short_uuid` via `sub-map.conf`; if empty, `return 404;`; otherwise `proxy_pass https://ttv.xinfra.ru/$remna_short_uuid;` with `proxy_ssl_server_name on;`, `proxy_set_header Host ttv.xinfra.ru;`, and `proxy_set_header User-Agent $http_user_agent;`.
- Create `/opt/remnanode/docker-compose.yml` defining `remnanode` (`network_mode: host`) and `sub-proxy` (`nginx:alpine`, `2096:2096`, mounting `/root/cert/ollama.nikflora.ru:/certs:ro`).

- [ ] **Step 5: Execute `vpn-timeweb` cutover and update `acme.sh` reload hook**

Run on `vpn-timeweb`:
```bash
sudo systemctl stop x-ui && sudo systemctl disable x-ui
cd /opt/remnanode && sudo docker compose up -d
```
Update `acme.sh` `--reloadcmd` on `vpn-timeweb` to `"docker restart remnanode sub-proxy"`. Delete temporary `/tmp/xui-migrate/` DB copies.

---

### Task 8: End-to-End Verification, Port Hardening & Token Rotation

**Files:**
- None (live verification across k3s, `vpn-timeweb`, `vpn-finka`)

**Interfaces:**
- Consumes: All deliverables from Tasks 1–7.
- Produces: Verified migration across all spec acceptance criteria.

- [ ] **Step 1: Verify legacy raw keys and legacy subscription URL on `ollama.nikflora.ru`**

1. Test an existing raw `vless://` link to `ollama.nikflora.ru:443` → passes traffic, egress IP `72.56.97.194`.
2. Test an existing raw `hy2://` link to `ollama.nikflora.ru:443` → passes traffic, egress IP `72.56.97.194`.
3. Run:
```bash
curl -fsS -A "v2rayN/7.0" "https://ollama.nikflora.ru:2096/fowammlaega/<known-subId>" | base64 -d | rg "ollama.nikflora.ru|nextcloud.nikflora.ru"
curl -s -o /dev/null -w "%{http_code}\n" "https://ollama.nikflora.ru:2096/fowammlaega/invalid-sub-id"
```
Expected: known `subId` returns HTTP 200 containing both `ollama.nikflora.ru` and `nextcloud.nikflora.ru`; invalid `subId` returns `404`.

- [ ] **Step 2: Verify new subscription URL and internal k3s `xray` proxy**

1. Open `https://ttv.xinfra.ru/<shortUuid>` in browser and VPN client → renders subscription page and imports both NL and FI configs.
2. Check internal cluster `xray`:
```bash
kubectl -n networking logs deploy/xray --tail=20
```
Expected: `xray` pod healthy with zero connection errors to `ollama.nikflora.ru:443`.

- [ ] **Step 3: Close legacy `:45876` panel port and verify firewall**

Remove/deny `45876/tcp` on both `vpn-timeweb` and `vpn-finka`. Verify from an external IP (e.g. from `vpn-finka` probing `vpn-timeweb:2222` and `:45876`, and vice versa):
```bash
nc -zv -w 3 72.56.97.194 2222; nc -zv -w 3 72.56.97.194 45876
```
Expected: both time out / refused from non-home IPs, while `remnawave` in k3s (`37.192.4.54`) keeps both nodes `Connected`.

- [ ] **Step 4: Security hygiene**

Remind the operator to rotate/revoke the Timeweb Cloud API token that was pasted in chat during planning.
