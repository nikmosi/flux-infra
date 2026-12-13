# Git Showcase Homepage & Automated LLM Describer (`forgejo-describer`)

**Date:** 2026-12-13
**Status:** Draft for review
**Scope:** Two coordinated deliverables:
1. Custom Forgejo homepage (`home.tmpl`) in `flux` (`clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml`).
2. Standalone Rust CronJob service (`forgejo-describer`) in `/home/nik/git-repos/forgejo-describer` (`git.xinfra.ru/nikmosi/forgejo-describer`) with CI/CD, Helm chart, and Flux deployment.

---

## 1. Goals & Constraints

- Replace the current AI-slop Forgejo homepage with a **project-only resume/showcase** (no personal PII: no name, photo, bio, or contact info) in a **Radicle × Ghostty** aesthetic.
- Shareable filtered portfolio links via URL query parameters (`?tag=devops`, `?tag=devops,rust`, `?tag=devops&tag=rust`).
- **No custom admin panel:** Forgejo's native repository settings (`Description` + `Topics`) are the single source of truth.
- Hide unwanted public repos from the showcase using a reserved topic (`hide`).
- Automatically generate **ponytail-style** concise descriptions and tags for public repos via an OpenAI-compatible LLM, without ever overwriting manual edits unless explicitly requested (`ai-refresh` topic).
- Strict security: private repositories must never leak to the homepage or to an external LLM; no XSS on the frontend; least-privilege credentials and hardened Kubernetes execution.

---

## 2. Deliverable 1: Forgejo Homepage (`home.tmpl`)

**Target file:** `clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml`

### 2.1 Visual Design System (Radicle Palette + Ghostty Terminal Filter)

- **Layout:** Single centered Unix `man(1)`-style column (`max-width: 820px`, generous breathing room around it). Zero multi-column SaaS cards, zero drop shadows (`box-shadow: none`), zero rounded pills (`border-radius: 0px`).
- **Typography:** 100% monospace (`"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`). Base size `15px`, `line-height: 1.45`. No oversized 48px hero `h1`; hierarchy comes from UPPERCASE section headers, color, weight, and hanging indentation (`padding-left: 1.5rem` on section bodies).
- **Color tokens** via CSS `light-dark(...)` with Forgejo theme fallback:
  - Canvas background: `light-dark(#f5f5ff, #0a0d10)`
  - Elevated surface (terminal bar): `light-dark(#efefff, #14151a)`
  - Primary text: `light-dark(#232563, #f9f9fb)`
  - Secondary text (descriptions): `light-dark(#434583, #d9d9db)`
  - Dim metadata (language, date, counts): `light-dark(#5a5a7a, #9b9bb1)`
  - Section headers & code accent (ice-cyan): `light-dark(#1f3f8a, #bbeeff)`
  - Active filter tag fill (indigo): `#9999ff` with dark text `#0a0d10`
  - Hairline & dashed borders: `light-dark(#dbdbff, #24252d)` and `1px dashed` on interactive/framed elements.
- **Links:** `text-decoration: underline dashed` with `text-underline-offset: 4px`.

### 2.2 Page Structure

1. **Terminal Filter Window (Ghostty-inspired, Radicle-styled `0px` corners, `1px dashed` border):**
   - Minimal top bar: left/center `git.xinfra.ru — public projects`, right utilitarian action link: `sign in →` (guest, `/user/login`) or `dashboard →` (signed in, `/dashboard`).
   - Live CLI prompt line synced to active URL filters:
     `$ ls --public --tag=devops,rust` (or `$ ls --public` when unfiltered) with right-aligned counter `[4 / 12]`.
   - Interactive tag bar below the prompt: unique tags aggregated from visible repos sorted by frequency (then alphabetically), plus `[clear]` when any tag is active.
2. **Projects Section (`PROJECTS` uppercase header in `#bbeeff`, body indented):**
   - Each repository is a dense monospace entry separated by `1px dashed` bottom border:
     - **Line 1:** repository name (`<a>` to `html_url`, bold) + right-aligned dim metadata (`Rust · 2026-10`).
     - **Line 2 (indented):** concise ponytail description (or dim `—` if empty).
     - **Line 3 (indented):** clickable `#tag` buttons (toggling a tag updates both the filter and URL).
   - Empty states: loading indicator (`loading repositories...`), zero matches (`no repositories match --tag=...` + `[clear]`), and API error fallback.

### 2.3 Data Fetching, Filtering & Frontend Security

- **API call:** `fetch("{{AppSubUrl}}/api/v1/repos/search?limit=100&sort=updated&order=desc", { credentials: "omit" })` (verified: Forgejo returns `topics` directly in this endpoint).
  - `credentials: "omit"` guarantees session cookies are never sent, so private repositories never appear even when the owner is logged in.
- **Client-side visibility rules:**
  - Exclude `private === true`, `internal === true`, `fork === true`, `archived === true`, and any repo whose `topics` include `hide`.
  - Strip reserved control topics (`hide`, `ai-refresh`) from displayed tags and filter pills.
- **URL tag parsing & sync:**
  - Parse all `tag` query parameters, splitting comma-separated values (`?tag=devops`, `?tag=devops,rust`, `?tag=devops&tag=rust`), normalized to lowercase and deduplicated.
  - Multi-tag semantics: **AND** (a repo must contain all selected tags).
  - Clicking any tag updates `window.history.replaceState` with `?tag=t1,t2` (or removes `?tag` when cleared).
- **XSS prevention:** All dynamic DOM nodes are built exclusively via `document.createElement` and `textContent` (zero `innerHTML`). Repository URLs are validated to start with `https://`, `http://`, or `/`.

---

## 3. Deliverable 2: Rust LLM Describer (`forgejo-describer`)

**Repository:** `/home/nik/git-repos/forgejo-describer` → `git.xinfra.ru/nikmosi/forgejo-describer`

### 3.1 Architecture & Modules

Follows the exact layout and conventions of `/home/nik/git-repos/qinping-air-monitor`:

- `Cargo.toml` — minimal dependencies: `tokio`, `reqwest` (`rustls-tls`, `json`), `serde`, `serde_json`, `tracing`, `tracing-subscriber`, `base64`.
- `src/main.rs` — reads environment configuration, initializes structured logging, executes one sync pass, exits `0` on success or non-zero on fatal failure.
- `src/config.rs` — strongly typed config with `SecretString` wrapper (custom `Debug` prints `"[REDACTED]"`).
- `src/forgejo.rs` — Forgejo REST client with **two separate HTTP paths**:
  - **Anonymous client (no `Authorization` header):** `list_public_repos()`, `get_readme()`, `list_root_entries()`.
  - **Authenticated client (`Authorization: token ...`):** `update_description()`, `update_topics()` — used exclusively for writes on already-verified public repos.
- `src/llm.rs` — OpenAI-compatible `POST /chat/completions` client, ponytail system prompt, strict JSON parsing, and output sanitization.
- `src/sync.rs` — candidate selection, tag merging, and idempotent orchestration (`DRY_RUN` support).

### 3.2 Environment Configuration

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `FORGEJO_URL` | Yes | — | Internal base URL (`http://forgejo-http.developer-tools.svc.cluster.local:3000`) |
| `FORGEJO_OWNER` | Yes | — | Target user/org whose public repos are synced (`nikmosi`) |
| `FORGEJO_TOKEN` | Yes (unless `DRY_RUN=true`) | — | Scoped Forgejo token (`write:repository` only) |
| `LLM_BASE_URL` | Yes | — | OpenAI-compatible API base URL (e.g., `https://api.openai.com/v1`) |
| `LLM_API_KEY` | Yes | — | LLM provider API key |
| `LLM_MODEL` | Yes | — | Model identifier |
| `DRY_RUN` | No | `false` | Log proposed description/tag updates without writing to Forgejo |

### 3.3 Sync Algorithm (Idempotent Single Pass)

1. Fetch all public repos for `FORGEJO_OWNER` anonymously via `GET /api/v1/repos/search` with pagination (`page=1..N`, `limit=50`).
2. Select candidates where:
   - `private == false && internal == false && fork == false && archived == false`
   - `topics` does **not** contain `hide`
   - `description.trim().is_empty()` **OR** `topics` contains `ai-refresh`
3. For each candidate, fetch anonymously:
   - `README.md` (case-insensitive fallback `readme.md` if needed), decoded from base64 and truncated to **8,192 bytes** on a UTF-8 boundary.
   - Top-level directory entry names only (`GET /api/v1/repos/{owner}/{repo}/contents`, names only — never file contents).
4. Call LLM with system prompt enforcing **ponytail style**:
   - Output strict JSON: `{"description": "...", "topics": ["..."]}`.
   - `description`: 1 crisp English sentence, ≤ 140 chars, states what the tool does and why, zero marketing fluff ("blazing fast", "modern", "powerful", "seamless"), zero emojis.
   - `topics`: 2–5 lowercase tags, preferring the canonical vocabulary (`devops`, `k8s`, `rust`, `python`, `go`, `nix`, `homelab`, `cli`, `monitoring`, `mcp`, `gitops`, `self-hosted`, `bot`, `security`).
5. Validate & sanitize LLM output:
   - Strip control chars/newlines from `description`; reject if empty; truncate safely to ≤ 140 chars.
   - Filter `topics` against `^[a-z0-9][a-z0-9-]{0,30}$`, reject reserved tags (`hide`, `ai-refresh`), deduplicate, cap at 5 generated tags.
   - Merge with existing manual topics (preserving manual tags, removing `ai-refresh`).
6. If `DRY_RUN=true`, log the diff. Otherwise `PATCH /api/v1/repos/{owner}/{repo}` and `PUT /api/v1/repos/{owner}/{repo}/topics` using the authenticated client. Continue processing remaining repos if one fails, and exit non-zero at the end if any repo failed.

### 3.4 Packaging, CI/CD & Cluster Deployment

- **`Dockerfile`:** Multi-stage `rust` (`x86_64-unknown-linux-musl`) → `FROM scratch` with `/etc/ssl/certs/ca-certificates.crt` and `USER 10001:10001`.
- **`.forgejo/workflows/image.yml`:** Matches `qinping-air-monitor` — builds and pushes `zot.xinfra.ru/forgejo-describer` on `v*` tags and `workflow_dispatch`.
- **`.bumpversion.toml`:** Manages `Cargo.toml` and `helm/Chart.yaml` versions.
- **`helm/` chart:** Deploys a hardened Kubernetes `CronJob` (default schedule `0 */6 * * *`, `concurrencyPolicy: Forbid`, `activeDeadlineSeconds: 300`, `backoffLimit: 1`, `successfulJobsHistoryLimit: 2`, `failedJobsHistoryLimit: 3`).
- **Flux integration (`flux` repo):**
  - `clusters/my-cluster/sources/forgejo-describer.yaml` (`GitRepository`)
  - `clusters/my-cluster/releases/apps/forgejo-describer.yaml` (`HelmRelease` in `developer-tools`, `imagePullSecrets: [zot-reader]`, `existingSecret: forgejo-describer`)
  - `clusters/my-cluster/secrets/forgejo-describer.enc.yaml` (SOPS-encrypted `FORGEJO_TOKEN` + `LLM_API_KEY`)

---

## 4. Security Summary

| Threat | Mitigation |
|---|---|
| Private repo leaked on homepage | `credentials: "omit"` on Forgejo API fetch; client-side guard on `private`/`internal`. |
| Private repo code sent to external LLM | All `GET` calls (repo list, README, root file names) are **unauthenticated**; private repos are inaccessible to the reader client even if filter code has a bug. |
| Over-privileged Forgejo token | Dedicated token scoped strictly to `write:repository` (no `admin`, `user`, `organization`). |
| Prompt injection via `README.md` | README isolated as untrusted input, truncated to 8 KB; strict JSON schema validation, length cap, tag regex, and blocklist preventing LLM from emitting `hide`/`ai-refresh`. |
| XSS on homepage via repo metadata | Zero `innerHTML`; strict `createElement` + `textContent`; URL scheme allowlist. |
| Secret leakage in logs / cluster | SOPS-encrypted Secret; `SecretString` redacts `Debug`; `FROM scratch`, non-root `10001:10001`, `readOnlyRootFilesystem: true`, `drop: [ALL]`, `RuntimeDefault` seccomp. |

---

## 5. Verification Plan

1. **Rust unit & mock HTTP tests (`cargo test`):**
   - Candidate filtering (private, internal, fork, archived, `hide`, empty description, `ai-refresh`, already described).
   - LLM response sanitization (newlines, >140 chars, invalid tag chars, injected `hide`/`ai-refresh`, malformed JSON).
   - Manual tag preservation + `ai-refresh` removal.
   - Mock HTTP test asserting `GET` requests carry **no** `Authorization` header while `PATCH`/`PUT` requests carry `Authorization: token ...`.
2. **Homepage verification (`home.tmpl`):**
   - Render & test in Firefox via `open-browser-control` against live `git.xinfra.ru` public API: visual check (Radicle `#0a0d10`/`#bbeeff`/`0px`/`dashed`), `?tag=devops`, `?tag=devops,rust`, `[clear]`, `hide` exclusion, zero console errors.
3. **End-to-end dry-run:**
   - Run `forgejo-describer` locally with `DRY_RUN=true` against `https://git.xinfra.ru` before enabling writes in the cluster.
