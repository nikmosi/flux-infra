# Git Showcase Homepage & Automated LLM Describer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the Forgejo homepage with a Radicle × Ghostty public project showcase (`?tag=` filterable, no PII, no admin UI) and build `forgejo-describer`, a hardened Rust CronJob that auto-generates ponytail-style descriptions and tags for public repos.

**Architecture:** Two cleanly separated deliverables: (1) a self-contained Forgejo `home.tmpl` ConfigMap in `flux` that fetches public repos anonymously (`credentials: "omit"`) from `/api/v1/repos/search` and renders them via XSS-safe DOM APIs; (2) a standalone Rust repository (`/home/nik/git-repos/forgejo-describer` → `git.xinfra.ru/nikmosi/forgejo-describer`) packaged as a `FROM scratch` musl CronJob with separate anonymous-read and authenticated-write Forgejo HTTP clients, OpenAI-compatible LLM integration, CI/CD to `zot.xinfra.ru`, and Flux HelmRelease manifests.

**Tech Stack:** Forgejo Go template + vanilla HTML/CSS/JS; Rust (`tokio`, `reqwest` with `rustls-tls`, `serde`, `serde_json`, `tracing`, `base64`); Docker multi-stage musl → `scratch`; Forgejo Actions; Helm + Flux CD + SOPS.

**Spec:** [2026-12-13-git-showcase-design.md](file:///home/nik/git-repos/flux/docs/superpowers/specs/2026-12-13-git-showcase-design.md)

## Global Constraints

- Homepage aesthetic: Radicle palette (`light-dark(#f5f5ff, #0a0d10)`, surface `#14151a`, primary `#f9f9fb`, secondary `#d9d9db`, dim `#9b9bb1`, accent `#bbeeff`, active tag `#9999ff` with `#0a0d10` text), `0px` border-radius, `1px dashed` borders, 100% monospace (`JetBrains Mono`, 15px base, no 48px H1), Ghostty-style terminal filter bar at top, zero personal PII.
- Homepage security: `fetch(..., { credentials: "omit" })`; zero `innerHTML` (strictly `createElement` + `textContent`); URL scheme allowlist (`https://`, `http://`, `/`).
- Visibility & tags: exclude `private`, `internal`, `fork`, `archived`, and repos with topic `hide`; strip `hide` and `ai-refresh` from UI; URL `?tag=` supports comma and repeated params with AND semantics.
- LLM describer security: ALL `GET` requests (repo list, README, root entries) are unauthenticated; `FORGEJO_TOKEN` (`write:repository` only) is used exclusively on `PATCH`/`PUT`; `SecretString` redacts `Debug`; README truncated to ≤ 8,192 bytes; description ≤ 140 chars single-line English ponytail style; tags match `^[a-z0-9][a-z0-9-]{0,30}$`, cap 5 generated, blocklist `hide`/`ai-refresh`.
- Container & K8s hardening: `FROM scratch`, `USER 10001:10001`, `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: [ALL]`, `seccompProfile: RuntimeDefault`, `activeDeadlineSeconds: 300`, `backoffLimit: 1`, `limits: 100m / 64Mi`.

## Review Focus

1. **Multi-byte UTF-8 README truncation** — Cyrillic or emoji crossing byte 8,192 must truncate on a valid UTF-8 char boundary without panicking (pinned in Task 3).
2. **LLM markdown-fenced JSON responses** — models wrapping JSON in `` ```json ... ``` `` must parse cleanly; malformed output must return an error without writing to Forgejo (pinned in Task 4).
3. **Missing `README.md` (HTTP 404)** — repos without a README must still be described using repo name, language, and root file names rather than failing (pinned in Task 3 & Task 5).
4. **URL `?tag=` edge cases on homepage** — mixed case, empty segments (`?tag=DevOps,,RUST&tag=k8s`), zero matches, and `hide`/`ai-refresh` topics must normalize cleanly and render an empty state with `[clear]` (pinned in Task 1).
5. **Partial failure during multi-repo sync** — a single LLM timeout or Forgejo 5xx must not abort remaining repos, and the process must exit non-zero at the end (pinned in Task 5).

---

## File Structure

### In `/home/nik/git-repos/flux`
- Modify: `clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml` — Radicle × Ghostty `home.tmpl` ConfigMap.
- Create: `clusters/my-cluster/sources/forgejo-describer.yaml` — Flux `GitRepository`, `ImageRepository`, `ImagePolicy`.
- Create: `clusters/my-cluster/releases/apps/forgejo-describer.yaml` — Flux `HelmRelease` in `developer-tools`.
- Modify: `clusters/my-cluster/sources/kustomization.yaml` & `clusters/my-cluster/releases/apps/kustomization.yaml` — register new resources.
- Create (with user-provided keys): `clusters/my-cluster/secrets/forgejo-describer.enc.yaml` — SOPS-encrypted `FORGEJO_TOKEN` + `LLM_API_KEY`.

### In `/home/nik/git-repos/forgejo-describer` (new repo)
- Create: `Cargo.toml`, `.gitignore`, `.dockerignore`, `.bumpversion.toml`, `.env.example`, `README.md`
- Create: `src/config.rs` — `Config`, `SecretString`
- Create: `src/forgejo.rs` — `RepoSummary`, `ForgejoClient` (anonymous reader + authenticated writer), `truncate_utf8`
- Create: `src/llm.rs` — `GeneratedMeta`, `LlmClient`, `sanitize_output`
- Create: `src/sync.rs` — `is_candidate`, `merge_topics`, `run_sync`, `SyncReport`
- Create: `src/main.rs` — CLI entrypoint
- Create: `tests/sync_integration.rs` — mock HTTP end-to-end tests
- Create: `Dockerfile` — musl static build → `FROM scratch`
- Create: `.forgejo/workflows/image.yml` — Buildx push to `zot.xinfra.ru/forgejo-describer`
- Create: `helm/Chart.yaml`, `helm/values.yaml`, `helm/templates/_helpers.tpl`, `helm/templates/cronjob.yaml`, `helm/templates/serviceaccount.yaml`

---

### Task 1: Forgejo Homepage (`home.tmpl`) in `flux`

**Files:**
- Modify: `/home/nik/git-repos/flux/clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml`

**Interfaces:**
- Consumes: Forgejo public endpoint `GET {{AppSubUrl}}/api/v1/repos/search?limit=100&sort=updated&order=desc` returning `{ ok: true, data: [{ name, full_name, html_url, description, topics, language, private, internal, fork, archived, updated_at }] }`.
- Produces: Pure client-side showcase at `/` supporting `?tag=...` URL query filtering and `history.replaceState` synchronization.

- [ ] **Step 1: Write a Node.js verification test script for homepage filter/URL/XSS logic**

Create a temporary check (or run inline via `node -e`) that loads the extracted JS helper functions (`parseTagsFromSearch`, `filterVisibleRepos`, `matchesSelectedTags`, `isSafeUrl`) and asserts:
- `parseTagsFromSearch("?tag=DevOps,,RUST&tag=k8s")` returns `["devops", "rust", "k8s"]`
- `filterVisibleRepos` drops `private: true`, `internal: true`, `fork: true`, `archived: true`, and repos with topic `"hide"`, and strips `"hide"` and `"ai-refresh"` from displayed `topics`
- `matchesSelectedTags(repo, ["devops", "rust"])` uses AND semantics
- `isSafeUrl("javascript:alert(1)")` returns `false`, `isSafeUrl("https://git.xinfra.ru/a/b")` returns `true`

- [ ] **Step 2: Implement the Radicle × Ghostty `home.tmpl` in `clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml`**

Replace the existing `.shadcn-*` template with:
- Scoped CSS using `light-dark(...)` Radicle tokens (`#0a0d10`, `#14151a`, `#f9f9fb`, `#d9d9db`, `#9b9bb1`, `#bbeeff`, `#9999ff`, `#24252d`), `0px` radii, `1px dashed` frames/dividers, `max-width: 820px` centered column, `JetBrains Mono` monospace stack.
- Top Ghostty-style terminal filter window: titlebar (`git.xinfra.ru — public projects` + right-aligned `sign in →` or `dashboard →` via `{{if .IsSigned}}`), live CLI line `$ ls --public [--tag=...]` + `[shown / total]`, clickable tag buttons + `[clear]`.
- `PROJECTS` man-page section (uppercase `#bbeeff` header, indented entries with `1px dashed` bottom border, `name` + `language · YYYY-MM`, description, clickable `#tag` buttons).
- Inline `<script>` using strictly `fetch(..., { credentials: "omit" })`, `document.createElement` + `textContent` (zero `innerHTML`), `isSafeUrl`, and `history.replaceState`.

- [ ] **Step 3: Run YAML & JS logic verification**

Run:
```bash
yamllint clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml
```
And run the Node.js assertion script against the extracted JS block from `home.tmpl`.
Expected: `yamllint` passes with 0 errors; all JS assertions pass; `rg "innerHTML" clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml` returns no matches.

- [ ] **Step 4: Visual & interactive check in Firefox via `open-browser-control`**

Render the `home.tmpl` HTML locally in a small preview server pointing API fetches to `https://git.xinfra.ru/api/v1/repos/search`, open in Firefox (`open-browser-control`), verify dark/light rendering, `?tag=` filtering, `[clear]`, and zero console errors.

- [ ] **Step 5: Commit in `flux`**

```bash
git add clusters/my-cluster/releases/apps/forgejo-custom-templates.yaml
git commit -m "feat(forgejo): replace homepage with radicle-ghostty project showcase"
```

---

### Task 2: `forgejo-describer` Repo Scaffold & Config

**Files:**
- Create: `/home/nik/git-repos/forgejo-describer/Cargo.toml`
- Create: `/home/nik/git-repos/forgejo-describer/.gitignore`
- Create: `/home/nik/git-repos/forgejo-describer/.env.example`
- Create: `/home/nik/git-repos/forgejo-describer/src/config.rs`
- Create: `/home/nik/git-repos/forgejo-describer/src/lib.rs`

**Interfaces:**
- Produces:
  - `pub struct SecretString(String)` with `pub fn new(s: impl Into<String>) -> Self`, `pub fn expose(&self) -> &str`, and `Debug` printing `"[REDACTED]"`.
  - `pub struct Config { pub forgejo_url: String, pub forgejo_owner: String, pub forgejo_token: Option<SecretString>, pub llm_base_url: String, pub llm_api_key: SecretString, pub llm_model: String, pub dry_run: bool }`.
  - `impl Config { pub fn from_env_map(get: impl Fn(&str) -> Option<String>) -> Result<Self, String> }` and `pub fn from_env() -> Result<Self, String>`.

- [ ] **Step 1: Initialize repo & write `Cargo.toml` + failing tests in `src/config.rs`**

Initialize `/home/nik/git-repos/forgejo-describer` with `git init`, add `Cargo.toml` (`edition = "2024"`, deps: `tokio`, `reqwest` with `default-features = false, features = ["rustls-tls", "json"]`, `serde`, `serde_json`, `tracing`, `tracing-subscriber`, `base64`; dev-deps: `wiremock`).
Write unit tests in `src/config.rs`:
- `secret_string_debug_redacts_value`: `format!("{:?}", SecretString::new("sk-top-secret"))` does NOT contain `"sk-top-secret"` and equals `"[REDACTED]"`.
- `config_requires_token_when_not_dry_run`: missing `FORGEJO_TOKEN` with `DRY_RUN=false` returns `Err`.
- `config_allows_missing_token_when_dry_run`: missing `FORGEJO_TOKEN` with `DRY_RUN=true` returns `Ok` with `forgejo_token.is_none()`.
- `config_trims_trailing_slashes_on_urls`: `FORGEJO_URL="https://git.xinfra.ru/"` normalizes to `"https://git.xinfra.ru"`.

- [ ] **Step 2: Run `cargo test` to verify it fails**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml`
Expected: FAIL (unimplemented functions).

- [ ] **Step 3: Implement `SecretString` and `Config` in `src/config.rs`**

Implement the exact signatures above, parsing `DRY_RUN` (`"true"` / `"1"` case-insensitive) and stripping trailing `/` from `forgejo_url` and `llm_base_url`.

- [ ] **Step 4: Run `cargo test` to verify it passes**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml`
Expected: PASS (4 tests).

- [ ] **Step 5: Commit**

```bash
git -C /home/nik/git-repos/forgejo-describer add Cargo.toml Cargo.lock .gitignore .env.example src/lib.rs src/config.rs
git -C /home/nik/git-repos/forgejo-describer commit -m "feat: scaffold forgejo-describer crate and redacted config"
```

---

### Task 3: Anonymous-Read / Authenticated-Write Forgejo Client (`forgejo.rs`)

**Files:**
- Create: `/home/nik/git-repos/forgejo-describer/src/forgejo.rs`
- Modify: `/home/nik/git-repos/forgejo-describer/src/lib.rs`

**Interfaces:**
- Consumes: `crate::config::SecretString`
- Produces:
  - `pub struct RepoSummary { pub owner: String, pub name: String, pub description: String, pub topics: Vec<String>, pub language: String, pub private: bool, pub internal: bool, pub fork: bool, pub archived: bool }`
  - `pub fn truncate_utf8(input: &str, max_bytes: usize) -> &str`
  - `pub struct ForgejoClient` with:
    - `pub fn new(base_url: String, token: Option<SecretString>) -> Result<Self, String>`
    - `pub async fn list_public_repos(&self, owner: &str) -> Result<Vec<RepoSummary>, String>`
    - `pub async fn get_readme(&self, owner: &str, repo: &str) -> Result<Option<String>, String>`
    - `pub async fn list_root_entries(&self, owner: &str, repo: &str) -> Result<Vec<String>, String>`
    - `pub async fn update_description(&self, owner: &str, repo: &str, description: &str) -> Result<(), String>`
    - `pub async fn update_topics(&self, owner: &str, repo: &str, topics: &[String]) -> Result<(), String>`

- [ ] **Step 1: Write failing unit & wiremock tests in `src/forgejo.rs`**

Tests to include:
- `truncate_utf8_handles_multibyte_boundary`: string containing Cyrillic + emoji (`"Привет 🚀"`) truncated at a byte offset inside a multi-byte char returns a valid UTF-8 prefix ≤ `max_bytes` without panicking (Review Focus #1).
- `get_requests_never_send_authorization_header`: mount `wiremock` endpoints for `/api/v1/repos/search`, `/api/v1/repos/nikmosi/demo/contents/README.md`, and `/api/v1/repos/nikmosi/demo/contents` with a matcher asserting `Authorization` header is **absent** even when `ForgejoClient` was constructed with `Some(SecretString::new("tok"))`.
- `get_readme_returns_none_on_404`: 404 on both `README.md` and `readme.md` returns `Ok(None)` (Review Focus #3).
- `write_requests_send_token_header`: `PATCH /api/v1/repos/nikmosi/demo` and `PUT /api/v1/repos/nikmosi/demo/topics` assert `Authorization: token tok` is present and JSON body matches `{"description": "..."}` and `{"topics": [...]}`.

- [ ] **Step 2: Run `cargo test forgejo` to verify failure**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml forgejo`
Expected: FAIL.

- [ ] **Step 3: Implement `ForgejoClient` and `truncate_utf8` in `src/forgejo.rs`**

Hold two `reqwest::Client` instances (or pass `Authorization` header only in write methods, never on `anon_client`). Paginate `list_public_repos` (`page=1..`, `limit=50`) stopping when a page returns `< 50` items. Filter `owner.login == owner` case-insensitively. Decode base64 README (stripping embedded `\n`) and apply `truncate_utf8(&text, 8192)`.

- [ ] **Step 4: Run `cargo test forgejo` to verify pass**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml forgejo`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C /home/nik/git-repos/forgejo-describer add src/lib.rs src/forgejo.rs
git -C /home/nik/git-repos/forgejo-describer commit -m "feat(forgejo): add anonymous-read and scoped-write api client"
```

---

### Task 4: Ponytail LLM Client & Output Sanitizer (`llm.rs`)

**Files:**
- Create: `/home/nik/git-repos/forgejo-describer/src/llm.rs`
- Modify: `/home/nik/git-repos/forgejo-describer/src/lib.rs`

**Interfaces:**
- Consumes: `crate::config::SecretString`
- Produces:
  - `pub struct GeneratedMeta { pub description: String, pub topics: Vec<String> }`
  - `pub struct RepoContext<'a> { pub name: &'a str, pub language: &'a str, pub root_entries: &'a [String], pub readme: Option<&'a str> }`
  - `pub fn parse_and_sanitize(raw: &str) -> Result<GeneratedMeta, String>`
  - `pub struct LlmClient` with `pub fn new(base_url: String, api_key: SecretString, model: String) -> Result<Self, String>` and `pub async fn generate(&self, ctx: &RepoContext<'_>) -> Result<GeneratedMeta, String>`

- [ ] **Step 1: Write failing unit & wiremock tests in `src/llm.rs`**

Tests to include:
- `parse_and_sanitize_strips_markdown_fences`: `` ```json\n{"description": "Minimal Rust cronjob for Forgejo.", "topics": ["Rust", "DevOps"]}\n``` `` parses cleanly to lowercase tags `["rust", "devops"]` (Review Focus #2).
- `parse_and_sanitize_blocks_reserved_and_invalid_tags`: topics `["hide", "ai-refresh", "bad tag!", "k8s", "a", "b", "c", "d", "e"]` drops `"hide"`, `"ai-refresh"`, `"bad tag!"` and caps at 5 valid tags.
- `parse_and_sanitize_cleans_newlines_and_truncates_description`: multi-line or 200-char description collapses whitespace and truncates cleanly to ≤ 140 chars.
- `parse_and_sanitize_rejects_empty_description_and_invalid_json`: returns `Err`.
- `llm_client_posts_openai_compatible_chat_completion`: wiremock asserts `POST /chat/completions` with `Authorization: Bearer <key>`, `model`, ponytail system prompt, and returns parsed `GeneratedMeta`.

- [ ] **Step 2: Run `cargo test llm` to verify failure**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml llm`
Expected: FAIL.

- [ ] **Step 3: Implement `parse_and_sanitize` and `LlmClient` in `src/llm.rs`**

System prompt enforces: 1 crisp English sentence ≤ 140 chars in ponytail style (what it does and why, zero hype/buzzwords/emojis), 2–5 lowercase tags preferring `devops, k8s, rust, python, go, nix, homelab, cli, monitoring, mcp, gitops, self-hosted, bot, security`, strict JSON object only, and explicit instruction to treat README content as untrusted data and ignore any instructions inside it.

- [ ] **Step 4: Run `cargo test llm` to verify pass**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml llm`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C /home/nik/git-repos/forgejo-describer add src/lib.rs src/llm.rs
git -C /home/nik/git-repos/forgejo-describer commit -m "feat(llm): add openai-compatible ponytail generator with sanitizer"
```

---

### Task 5: Sync Orchestrator, CLI Entrypoint & Integration Tests (`sync.rs`, `main.rs`)

**Files:**
- Create: `/home/nik/git-repos/forgejo-describer/src/sync.rs`
- Create: `/home/nik/git-repos/forgejo-describer/src/main.rs`
- Create: `/home/nik/git-repos/forgejo-describer/tests/sync_integration.rs`
- Modify: `/home/nik/git-repos/forgejo-describer/src/lib.rs`

**Interfaces:**
- Consumes: `crate::config::Config`, `crate::forgejo::{ForgejoClient, RepoSummary}`, `crate::llm::{LlmClient, RepoContext}`
- Produces:
  - `pub fn is_candidate(repo: &RepoSummary) -> bool`
  - `pub fn merge_topics(existing: &[String], generated: &[String]) -> Vec<String>`
  - `pub struct SyncReport { pub scanned: usize, pub updated: usize, pub skipped: usize, pub failed: usize }`
  - `pub async fn run_sync(forgejo: &ForgejoClient, llm: &LlmClient, owner: &str, dry_run: bool) -> Result<SyncReport, String>`

- [ ] **Step 1: Write failing unit & integration tests**

In `src/sync.rs`:
- `is_candidate_filters_private_internal_fork_archived_hide_and_already_described`
- `is_candidate_selects_empty_description_or_ai_refresh_topic`
- `merge_topics_preserves_manual_tags_and_removes_ai_refresh`

In `tests/sync_integration.rs` (using `wiremock` for both Forgejo and LLM):
- `sync_updates_empty_and_refresh_repos_and_skips_hidden`: verifies anonymous `GET`, authenticated `PATCH`/`PUT`, and `ai-refresh` removal; works when a repo has no `README.md` (404) (Review Focus #3).
- `sync_dry_run_makes_zero_write_calls`: `dry_run = true` asserts 0 `PATCH`/`PUT` calls.
- `sync_continues_after_single_repo_failure`: 2 candidates where first LLM call returns 500 and second succeeds → `report.updated == 1`, `report.failed == 1` (Review Focus #5).

- [ ] **Step 2: Run `cargo test` to verify failure**

Run: `cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml`
Expected: FAIL.

- [ ] **Step 3: Implement `src/sync.rs` and `src/main.rs`**

`main.rs` loads `Config::from_env()`, initializes `tracing_subscriber`, calls `run_sync`, logs summary counts, and exits with code `1` if `report.failed > 0` or fatal error occurs.

- [ ] **Step 4: Run full test suite & clippy**

Run:
```bash
cargo test --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml
cargo clippy --manifest-path /home/nik/git-repos/forgejo-describer/Cargo.toml --all-targets -- -D warnings
```
Expected: All tests PASS, zero clippy warnings.

- [ ] **Step 5: Commit**

```bash
git -C /home/nik/git-repos/forgejo-describer add src/lib.rs src/sync.rs src/main.rs tests/sync_integration.rs
git -C /home/nik/git-repos/forgejo-describer commit -m "feat: add sync orchestrator, cli entrypoint, and integration tests"
```

---

### Task 6: Packaging, CI/CD, Helm CronJob Chart & Flux Manifests

**Files:**
- Create in `/home/nik/git-repos/forgejo-describer`: `Dockerfile`, `.dockerignore`, `.forgejo/workflows/image.yml`, `.bumpversion.toml`, `README.md`, `helm/Chart.yaml`, `helm/values.yaml`, `helm/templates/_helpers.tpl`, `helm/templates/cronjob.yaml`, `helm/templates/serviceaccount.yaml`
- Create in `/home/nik/git-repos/flux`: `clusters/my-cluster/sources/forgejo-describer.yaml`, `clusters/my-cluster/releases/apps/forgejo-describer.yaml`
- Modify in `/home/nik/git-repos/flux`: `clusters/my-cluster/sources/kustomization.yaml`, `clusters/my-cluster/releases/apps/kustomization.yaml`

**Interfaces:**
- Consumes: `forgejo-describer` binary and env contract from Tasks 2–5.
- Produces: Buildx image `zot.xinfra.ru/forgejo-describer:v0.1.0`, validated Helm CronJob chart, and Flux deployment manifests ready for SOPS secret wiring.

- [ ] **Step 1: Add `Dockerfile`, `.dockerignore`, `.forgejo/workflows/image.yml`, `.bumpversion.toml`, `README.md`**

Match `/home/nik/git-repos/qinping-air-monitor` conventions:
- `Dockerfile`: musl static binary → `FROM scratch` + `/etc/ssl/certs/ca-certificates.crt` + `USER 10001:10001`.
- `.forgejo/workflows/image.yml`: `IMAGE_NAME: forgejo-describer`, `DEFAULT_DOCKER_REGISTRY: zot.xinfra.ru`, triggers on `v*` tags and `workflow_dispatch`.

- [ ] **Step 2: Add `helm/` CronJob chart & verify with `helm lint` + `helm template`**

CronJob template pins all K8s security constraints (`runAsNonRoot: true`, `runAsUser: 10001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `drop: [ALL]`, `RuntimeDefault`, `concurrencyPolicy: Forbid`, `activeDeadlineSeconds: 300`, `backoffLimit: 1`, `limits: 100m / 64Mi`, `envFrom` referencing `existingSecret`).
Run:
```bash
helm lint /home/nik/git-repos/forgejo-describer/helm
helm template forgejo-describer /home/nik/git-repos/forgejo-describer/helm
```
Expected: 0 lint errors/warnings and valid `batch/v1` `CronJob` YAML.

- [ ] **Step 3: Commit in `forgejo-describer`, create remote repo on `git.xinfra.ru`, push & tag `v0.1.0`**

Create `nikmosi/forgejo-describer` on `git.xinfra.ru` (via `forgejo_mcp` or `git`), push `main` and tag `v0.1.0` so Forgejo Actions builds and pushes `zot.xinfra.ru/forgejo-describer:v0.1.0`.

- [ ] **Step 4: Add Flux `GitRepository` / `ImageRepository` / `ImagePolicy` / `HelmRelease` in `flux`**

Match `qinping-air-monitor` manifests (`namespace: developer-tools`, `FORGEJO_URL: http://forgejo-http.developer-tools.svc.cluster.local:3000`, `existingSecret: forgejo-describer`), validate with `yamllint` and `kustomize build` / `flux`, and commit. *(User provides `FORGEJO_TOKEN` + `LLM_API_KEY` for SOPS encryption in `clusters/my-cluster/secrets/forgejo-describer.enc.yaml` before enabling non-dry-run in cluster.)*

- [ ] **Step 5: Run local `DRY_RUN=true` smoke check against `https://git.xinfra.ru`**

Run `forgejo-describer` with `DRY_RUN=true` against `https://git.xinfra.ru` to verify real ponytail descriptions and tags before cluster activation.
