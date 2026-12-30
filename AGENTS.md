## Agent skills

### Issue tracker

Issues live in Forgejo at `git.xinfra.ru/nikmosi/flux-infra` (via `forgejo_mcp`, with `tea` CLI as fallback). See `docs/agents/issue-tracker.md`.

### Triage labels

Standard 5-label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Dev shell & validation

Run `kustomize`, `validate-*`, and `git commit` directly when already inside `devenv shell`; otherwise wrap them with `devenv shell -- <cmd>` so pre-commit hooks find `validate-kubernetes`, `validate-kustomize`, `validate-observability`, `validate-forgejo-showcase`, and `validate-utils` on `PATH`.
