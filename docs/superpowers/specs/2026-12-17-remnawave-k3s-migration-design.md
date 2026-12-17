# Remnawave Migration to Home k3s Cluster

**Date:** 2026-12-17
**Status:** Draft (pending review)
**Scope:** Migrate VPN user management and subscription distribution from standalone `3x-ui` instances on `vpn-timeweb` and `vpn-finka` to a centralized Remnawave stack in the home k3s cluster (`~/git-repos/flux`), preserving backward compatibility for all existing `ollama.nikflora.ru` clients and replacing the lost `finka.fluxus.org` domain.

---

## 1. Goals & Constraints

### Goals
- Centralize all VPN user management, traffic accounting, and node orchestration in the home k3s cluster under Flux CD.
- Serve unified multi-node subscriptions from the home cluster at `https://ttv.xinfra.ru`.
- Expose the Remnawave admin panel at `https://japan.xinfra.ru`, protected by existing Authelia ForwardAuth.
- Replace the lost `finka.fluxus.org` domain on `vpn-finka` with `nextcloud.nikflora.ru`.
- Retain both **VLESS + XHTTP + TLS (`:443/tcp`)** and **Hysteria2 + finalmask salamander (`:443/udp`)** on both VPS nodes.

### Hard Constraints
- **Zero breakage for existing `ollama.nikflora.ru` clients:**
  - Raw `vless://` and `hy2://` links must continue working without client-side reconfiguration (identical UUIDs, Hysteria2 passwords, XHTTP settings, salamander password, SNI, and `:443` port).
  - Existing subscription URLs (`https://ollama.nikflora.ru:2096/fowammlaega/<subId>`) must continue working and transparently deliver the unified Remnawave subscription.
- **No disruption to internal cluster `xray` proxy:** The cluster's `networking/xray` workload routes through `vpn-timeweb` and must continue working without requiring edits to `xray-config.enc.yaml`.
- **No operator lockout during cutover:** The operator currently connects through a tunnel on `vpn-timeweb`. `vpn-finka` must be migrated and verified first so the operator can switch their active tunnel to `nextcloud.nikflora.ru` before touching `vpn-timeweb`.
- **Fast rollback:** Keep `x-ui.service` and `/etc/x-ui/x-ui.db` intact (stopped and disabled, not purged) on both VPS nodes until migration is verified.

---

## 2. Topology, Domains, DNS & TLS

### Domain Map

| FQDN | DNS Provider | Target IP | Role | TLS Management |
| :--- | :--- | :--- | :--- | :--- |
| `japan.xinfra.ru` | Cloudflare | `37.192.4.54` (Home OpenWrt → Traefik) | Remnawave Admin Panel + API | Existing `wildcard-xinfra-ru-tls` (`cert-manager`) |
| `ttv.xinfra.ru` | Cloudflare | `37.192.4.54` (Home OpenWrt → Traefik) | Public Subscription Page & Endpoints | Existing `wildcard-xinfra-ru-tls` (`cert-manager`) |
| `ollama.nikflora.ru` | Timeweb | `72.56.97.194` (`vpn-timeweb`, NL) | VLESS XHTTP + Hysteria2 (`:443`), legacy sub proxy (`:2096`) | Existing `/root/cert/ollama.nikflora.ru/` (`acme.sh`) |
| `nextcloud.nikflora.ru` | Timeweb | `31.76.77.41` (`vpn-finka`, FI) | VLESS XHTTP + Hysteria2 (`:443`), replaces `finka.fluxus.org` | New cert via `acme.sh` in `/root/cert/nextcloud.nikflora.ru/` |

### Network & Control Plane Flow
- **Home router (OpenWrt, static WAN IP `37.192.4.54`)**: Already forwards `:443` and `:80` to `10.10.0.1` (Traefik). No new router port forwards are needed.
- **Control plane (`k3s` → VPS)**: Remnawave panel initiates outbound mTLS TCP connections to `remnanode` on each VPS at port `2222/tcp`.
- **VPS firewalling**:
  - `2222/tcp` restricted strictly to source IP `37.192.4.54/32` on both VPS nodes.
  - `443/tcp`, `443/udp` open publicly (VLESS XHTTP + Hysteria2).
  - `80/tcp` open for `acme.sh` HTTP-01 renewal (if HTTP-01 is used).
  - `2096/tcp` open publicly on `vpn-timeweb` only (legacy subscription reverse proxy).
  - `45876/tcp` (legacy `3x-ui` panel) closed after migration verification.
- **Availability behavior**: If the home internet link goes down, active VPN tunnels on `vpn-timeweb` and `vpn-finka` continue operating uninterrupted because client data traffic goes directly to the VPS nodes; only subscription refreshes and panel management pause until home connectivity returns.
- **VPS TLS renewal**: `acme.sh` cron jobs already exist on both VPS nodes. Configure `--reloadcmd` on both hosts to restart `remnanode` (and `sub-proxy` on `vpn-timeweb`) after certificate renewal.

---

## 3. Home k3s Architecture (`~/git-repos/flux`)

All new Kubernetes resources live declaratively in `~/git-repos/flux/clusters/my-cluster/` under Flux CD management, deployed in namespace `networking` (which already receives `wildcard-xinfra-ru-tls` via `reflector`).

### Database (Existing CNPG `lab-postgres`)
- Add `DatabaseRole` (`remnawave`) and `Database` (`remnawave`, owner `remnawave`) to `clusters/my-cluster/releases/apps/cnpg-databases.yaml`.
- Store the `remnawave-db-user` Kubernetes Secret encrypted via SOPS in `clusters/my-cluster/secrets/`.

### Workloads in `networking`
1. **`remnawave-valkey`** (Deployment + Service, 1 replica, Valkey 8 Alpine):
   - Internal-only Redis-compatible store (`remnawave-valkey.networking.svc.cluster.local:6379`) for BullMQ queues, sessions, and online telemetry.
2. **`remnawave`** (Deployment + Service, 1 replica, `remnawave/backend`):
   - Connects to `lab-postgres-rw.database.svc.cluster.local:5432/remnawave` and `remnawave-valkey:6379`.
   - Connects directly (no `HTTP_PROXY`) to `72.56.97.194:2222` and `31.76.77.41:2222` so there is zero circular dependency with `networking/xray`.
   - Exposes port `3000` (panel UI & API) and port `3001` (Prometheus metrics).
3. **`remnawave-subscription-page`** (Deployment + Service, 1 replica, `remnawave/subscription-page`):
   - Queries `http://remnawave.networking.svc.cluster.local:3000` over cluster-internal networking using a dedicated Remnawave API token (bypasses external Authelia).
   - Exposes port `3010` for subscription downloads and browser UI.

### Ingress & Security (Traefik)
- **`japan.xinfra.ru` → `remnawave:3000`**:
  - TLS: `wildcard-xinfra-ru-tls`.
  - Middleware: `traefik.ingress.kubernetes.io/router.middlewares: security-forwardauth-authelia@kubernetescrd`.
  - Remnawave native admin authentication remains enabled inside the app as a second layer.
- **`ttv.xinfra.ru` → `remnawave-subscription-page:3010`**:
  - TLS: `wildcard-xinfra-ru-tls`.
  - Publicly accessible (no Authelia middleware) so VPN clients and the `:2096` compatibility proxy can fetch subscriptions without interactive login.

### Secrets & Monitoring
- Create SOPS-encrypted `clusters/my-cluster/secrets/remnawave.enc.yaml` containing `DATABASE_URL`, `JWT_AUTH_SECRET`, `JWT_API_TOKENS_SECRET`, `METRICS_PASS`, `SUB_PAGE_API_TOKEN`, and `WEBHOOK_SECRET_HEADER`.
- Add a `ServiceMonitor` scraping `remnawave:3001/metrics` into the existing `kube-prometheus-stack`.

---

## 4. VPS Nodes & Backward Compatibility

### Node Deployment (`/opt/remnanode/docker-compose.yml`)
Both `vpn-timeweb` and `vpn-finka` run `remnawave/node` with:
- `network_mode: host` (required for optimal UDP/Hysteria2 performance and binding `:443/tcp` + `:443/udp`).
- `restart: unless-stopped`.
- Read-only bind mount `/root/cert/<domain>:/certs:ro`.
- `APP_PORT=2222` and `SSL_CERT` injected from the Remnawave panel's node certificate.

### Remnawave Config Profiles (1-to-1 Parity)
- **Profile `timeweb-nl`** (assigned to `vpn-timeweb`):
  - `VLESS + XHTTP + TLS` on `:443/tcp`, `serverName: ollama.nikflora.ru`, `alpn: ["h2", "http/1.1"]`, exact `xhttpSettings` from current `3x-ui` (`path: "/"`, `mode: "auto"`, `xPaddingBytes: "100-1000"`, `xPaddingObfsMode: true`, etc.), certs from `/certs/fullchain.pem` & `/certs/privkey.pem`.
  - `Hysteria2 + TLS + finalmask (salamander)` on `:443/udp`, `serverName: ollama.nikflora.ru`, `alpn: ["h3"]`, preserving the exact existing `salamander` password from `vpn-timeweb`'s `x-ui.db`.
- **Profile `finka-fi`** (assigned to `vpn-finka`):
  - `VLESS + XHTTP + TLS` on `:443/tcp`, `serverName: nextcloud.nikflora.ru`, certs from `/certs/fullchain.pem` & `/certs/privkey.pem`.
  - `Hysteria2 + TLS + finalmask (salamander)` on `:443/udp`, `serverName: nextcloud.nikflora.ru`.
- **Hosts & Internal Squads**:
  - Configure Remnawave Hosts for both NL (`ollama.nikflora.ru`) and FI (`nextcloud.nikflora.ru`) across XHTTP and Hysteria2 inbounds.
  - Organize users into Internal Squads so existing users keep access to their original servers (and unified subscriptions return both locations where intended).

### Legacy Subscription Compatibility Proxy (`vpn-timeweb:2096`)
- Alongside `remnanode` on `vpn-timeweb`, run a lightweight Nginx container listening on `:2096/tcp` with `/root/cert/ollama.nikflora.ru/{fullchain,privkey}.pem`.
- A migration script reads `x-ui.db` from `vpn-timeweb`, imports every client into Remnawave via API preserving their exact `vlessUuid` and Hysteria2 password, records the mapping `legacy_subId -> remnawave_shortUuid`, and generates an Nginx `map` file.
- Incoming `GET https://ollama.nikflora.ru:2096/fowammlaega/<subId>` requests are reverse-proxied to `https://ttv.xinfra.ru/<shortUuid>` preserving `User-Agent` and client headers so Happ, v2rayN, Hiddify, and other apps receive the right subscription format automatically.

---

## 5. Phased Migration & Verification Plan

### Phase 1: DNS & Home k3s Deployment (Zero VPS Impact)
1. Create DNS `A` record `nextcloud.nikflora.ru -> 31.76.77.41` via Timeweb API.
2. Create DNS records `japan.xinfra.ru` and `ttv.xinfra.ru` pointing to `37.192.4.54` in Cloudflare.
3. Commit CNPG database/role, SOPS secrets, Valkey, Remnawave, Subscription Page, Ingresses, and ServiceMonitor to `~/git-repos/flux`; wait for Flux reconciliation.
4. Verify `https://japan.xinfra.ru` (via Authelia) and `https://ttv.xinfra.ru` respond with valid `*.xinfra.ru` TLS.

### Phase 2: Pilot Migration on `vpn-finka` (Zero Impact on `vpn-timeweb`)
1. Issue TLS certificate for `nextcloud.nikflora.ru` via `acme.sh` on `vpn-finka` and configure `--reloadcmd`.
2. Configure firewall on `vpn-finka` (`2222/tcp` restricted to `37.192.4.54/32`).
3. Create `finka-fi` Config Profile and node in Remnawave; deploy `/opt/remnanode/docker-compose.yml`.
4. Stop and disable `x-ui.service` on `vpn-finka`, start `remnanode`.
5. **Verify**: node shows online in `japan.xinfra.ru`; test both VLESS XHTTP and Hysteria2 on `nextcloud.nikflora.ru` using a subscription from `https://ttv.xinfra.ru/...`.

### Phase 3: Switch Operator Tunnel & Migrate `vpn-timeweb`
1. **Operator safety step**: Switch operator's active VPN tunnel from `vpn-timeweb` to the newly verified `vpn-finka` (`nextcloud.nikflora.ru`) so cutting over `:443` on `vpn-timeweb` does not drop the operator's connection.
2. Run read-only export + Remnawave API import script for all clients from `vpn-timeweb` (`19` VLESS + `3` Hysteria2) and `vpn-finka` (`6` VLESS + `6` Hysteria2), preserving exact UUIDs/passwords and generating the Nginx `subId -> shortUuid` map for `:2096`.
3. Configure firewall on `vpn-timeweb` (`2222/tcp` restricted to `37.192.4.54/32`), create `timeweb-nl` Config Profile and node in Remnawave, prepare `/opt/remnanode/docker-compose.yml` (`remnanode` + `sub-proxy`).
4. Cutover (~15–30s downtime on `:443`):
   ```bash
   sudo systemctl stop x-ui && sudo systemctl disable x-ui
   cd /opt/remnanode && sudo docker compose up -d
   ```
5. Configure `acme.sh` `--reloadcmd` on `vpn-timeweb` to reload both `remnanode` and `sub-proxy`.

### Phase 4: End-to-End Verification & Cleanup
Verify every requirement before closing legacy panel ports:
- Existing raw `vless://` link to `ollama.nikflora.ru:443` connects and passes traffic.
- Existing raw `hy2://` link to `ollama.nikflora.ru:443` connects and passes traffic.
- Legacy subscription URL `https://ollama.nikflora.ru:2096/fowammlaega/<subId>` returns HTTP 200 with unified NL + FI configs.
- New subscription URL `https://ttv.xinfra.ru/<shortUuid>` works in browser and VPN clients.
- Internal k3s `networking/xray` proxy still routes traffic through `vpn-timeweb` successfully.
- Firewall blocks `2222/tcp` from non-home IPs and blocks `45876/tcp`.
- Post-migration security hygiene: rotate/revoke the Timeweb API token shared during planning.

### Rollback Procedure
If any verification fails on `vpn-timeweb`:
```bash
cd /opt/remnanode && sudo docker compose down
sudo systemctl enable --now x-ui
```
Original `3x-ui` state and `/etc/x-ui/x-ui.db` remain untouched and resume immediately.
