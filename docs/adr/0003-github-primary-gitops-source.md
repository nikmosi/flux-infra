# Use Private GitHub Repositories as Primary GitOps Source for Critical Infrastructure

We host the critical GitOps contour — `nikmosi/flux-infra` (cluster state reconciled by `FluxInstance` and updated by `ImageUpdateAutomation`) and `nikmosi/apps-charts` (Helm charts used by `cert-manager`, `forgejo`, `authelia`, and other core services) — as **private** repositories on **GitHub** as the primary source of truth, authenticated via dedicated SSH Deploy Keys (`Read/Write` for `flux-infra`, `Read-only` for `apps-charts`). Previously, Flux pulled both repositories from the in-cluster Forgejo instance, creating a circular dependency where an outage of Forgejo (or its CNPG, Longhorn, or Valkey dependencies) or a cold cluster bootstrap prevented Flux from reconciling or receiving GitOps recovery commits. Application-specific repositories (`forgejo-describer`, `qinping-air-monitor`, `twitch-sub-bot`, `gloria`) remain hosted on in-cluster Forgejo because their unavailability does not block cluster recovery.

## Considered Options

- **Move Forgejo (or a dedicated Git mirror) to an external VPS**: Rejected. Preserves self-hosting, but introduces another stateful host to maintain, monitor, and back up outside Kubernetes.
- **Push OCI artifacts to `ghcr.io` and switch Flux to `OCIRepository`**: Rejected. Breaks the pull cycle, but when Forgejo and its CI runners are down, recovery still requires manual local artifact pushes instead of a standard `git push`.
- **Move all 6 Flux `GitRepository` sources to GitHub**: Rejected. Unnecessary blast radius; the 4 non-critical app repos sit behind `sources` (`wait: false`) and do not block `infrastructure`, `releases`, or `forgejo` recovery.
- **Use a GitHub App instead of SSH Deploy Keys**: Rejected. Short-lived tokens are nice, but SSH Deploy Keys match existing `flux-system` / `apps-charts` SOPS secrets and keep cold-bootstrap setup minimal.

## Consequences

- `forgesync` excludes `^(flux-infra|apps-charts)(-archive)?$` across both `github` and `codeberg` targets via `defaults.exclude` to prevent push-mirror conflicts and accidental public mirroring of private repos.
- On in-cluster Forgejo, the original `flux-infra` and `apps-charts` repositories are renamed to `*-archive` (archived/read-only to preserve historical issues/PRs), and fresh read-only pull-mirrors from GitHub replace them as local backups.
- Issues and PRs for `flux-infra` (and `apps-charts`) move from Forgejo to GitHub (`gh` CLI), and `AGENTS.md` / `docs/agents/issue-tracker.md` are updated accordingly so work tracking stays available during cluster outages.
- Automated dependency updates for `flux-infra` and `apps-charts` move from the in-cluster `forgejo-renovate` job to the external GitHub Renovate App.
- Cold cluster bootstrap now depends only on GitHub access plus two externally backed-up keys: the `sops-age` private key and the `flux-system` SSH Deploy Key.
