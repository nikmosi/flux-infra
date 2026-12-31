## Agent skills

### Issue tracker

Issues and PRs for `flux-infra` live on GitHub at `github.com/nikmosi/flux-infra` (via `gh` CLI). Non-critical app repos (`forgejo-describer`, `qinping-air-monitor`, `twitch-sub-bot`, `gloria`) remain on in-cluster Forgejo (`git.xinfra.ru`, via `forgejo_mcp`). See `docs/agents/issue-tracker.md`.

### Triage labels

Standard 5-label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Dev shell & validation

Run `kustomize`, `validate-*`, and `git commit` directly when already inside `devenv shell`; otherwise wrap them with `devenv shell -- <cmd>` so pre-commit hooks find `validate-kubernetes`, `validate-kustomize`, `validate-observability`, `validate-forgejo-showcase`, and `validate-utils` on `PATH`.
