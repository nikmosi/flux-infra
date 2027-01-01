# Split GitOps into a Public GitOps Contour and a Private Operational Overlay

We publish `nikmosi/flux-infra` and `nikmosi/apps-charts` as **public** GitHub repositories under Apache-2.0 — forming the **Public GitOps Contour** — while isolating sensitive operational workloads, dashboards, helper utilities, and charts in a dedicated **private** GitHub repository (`nikmosi/flux-private`) as the **Private Operational Overlay**. Flux reconciles the **Private Operational Overlay** through a neutral `GitRepository` (`flux-private`, authenticated via a read-only SSH deploy key) and `Kustomization` with SOPS decryption in `clusters/my-cluster/kustomizations/stages.yaml`, keeping cluster reconciliation unified without disclosing private workloads in public manifests. Everything in the **Public GitOps Contour** enforces the **Secret Boundary**: Kubernetes Secrets stay SOPS-encrypted (`*.enc.yaml`), sensitive non-public identifiers (such as storage bucket UUIDs and personal OAuth account IDs) are injected via Flux `postBuild` variable substitution from SOPS-backed secrets, and local pre-commit hooks plus GitHub Actions CI block plaintext secrets and unencrypted `last-applied-configuration` annotations.

## Considered Options

- **Keep `flux-infra` and `apps-charts` private (status quo from ADR-0003)**: Rejected. Keeps all operational configuration private by default, but prevents sharing the homelab GitOps setup and reusable Helm charts publicly.
- **Publish `flux-infra` as-is relying only on SOPS encryption**: Rejected. Plaintext manifests, Helm values, dashboards, and helper scripts still expose sensitive operational topology, private workloads, and third-party identifiers even when Secret payloads are encrypted.
- **Host the Private Operational Overlay on in-cluster Forgejo**: Rejected. Reintroduces the circular bootstrap and recovery dependency on in-cluster Forgejo that [0003-github-primary-gitops-source.md](0003-github-primary-gitops-source.md) was written to eliminate.
- **Rewrite history and force-push to the existing GitHub repositories instead of recreating them fresh**: Rejected. GitHub can retain cached dangling Git objects and pull-request refs after a force-push; recreating both repositories fresh as public after passing a full-history scan removes residual exposure.

## Consequences

- Supersedes the private-visibility constraint of [0003-github-primary-gitops-source.md](0003-github-primary-gitops-source.md); GitHub primary hosting, in-cluster Forgejo retention for non-critical app repositories, and the cold-bootstrap recovery model remain in effect.
- `apps-charts` transitions to keyless public HTTPS consumption once public; `flux-infra` keeps a Read/Write SSH deploy key for `ImageUpdateAutomation`, and `flux-private` uses a dedicated Read-only SSH deploy key.
- `forgesync` excludes `^(flux-infra|flux-private|apps-charts)(-archive)?$` so neither the **Public GitOps Contour**, the **Private Operational Overlay**, nor the private in-cluster Forgejo **Archive Repositories** (`flux-infra-archive`, `apps-charts-archive`) are cross-mirrored by push-sync.
- Public contributions and maintenance commits are gated by git-hook guardrails (`secret-guardrails` and `detect-private-keys` on `pre-commit`, `trufflehog` on `pre-push`) and GitHub Actions CI alongside GitHub Secret Scanning and Push Protection.
