## Agent skills

### Issue tracker

Issues and PRs for `flux-infra` live on GitHub at `github.com/nikmosi/flux-infra` (via `gh` CLI). Non-critical app repos remain on in-cluster Forgejo. See `docs/agents/issue-tracker.md`.

### Triage labels

Standard 5-label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Dev shell & validation

Run `kustomize`, `sops`, `validate-*`, and hook-triggering `git` commands (`git commit`, `git push`, including `git push --delete`) directly when already inside `devenv shell`; otherwise wrap them with `devenv shell -- <cmd>` so git hooks refresh `.pre-commit-config.yaml` for the current worktree and find devenv scripts on `PATH`. Run `devenv shell -- validate-all` (or chain commands inside one `devenv shell -- bash -c '...'`) instead of spawning parallel `devenv shell` instances.

### Sibling repositories

Custom Helm charts consumed by `clusters/my-cluster/releases/` live in `/home/nik/git-repos/apps-charts`.
