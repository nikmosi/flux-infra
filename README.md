# flux-infra

Declarative GitOps repository for the `my-cluster` Kubernetes homelab cluster (`xinfra.ru`), reconciled by [FluxCD v2](https://fluxcd.io/) with [SOPS](https://getsops.io/) (`age`) secret encryption.

This repository is part of the **Public GitOps Contour** (alongside [apps-charts](https://github.com/nikmosi/apps-charts)). Restricted operational workloads are layered separately through a **Private Operational Overlay** — see [GLOSSARY.md](GLOSSARY.md) and [ADR-0004](docs/adr/0004-public-gitops-contour-and-private-overlay.md).

## Repository Layout

```text
.
├── clusters/my-cluster/
│   ├── flux-system/        # FluxInstance bootstrap manifest
│   ├── infrastructure/     # Namespaces, Traefik, Traefik configs, Cilium BGP, storage, cert-manager, RabbitMQ operators
│   ├── sources/            # HelmRepository, GitRepository, and ImageUpdateAutomation sources
│   ├── releases/           # Core HelmReleases (cert-manager, reflector)
│   │   ├── operators/      # Platform operators with CRDs (longhorn, kube-prometheus-stack, cnpg)
│   │   └── apps/           # Application HelmReleases, IngressRoutes, alerts, dashboards, PVCs
│   ├── kustomizations/     # Ordered Flux Kustomization stages (stages.yaml)
│   └── secrets/            # SOPS-encrypted Kubernetes Secrets (*.enc.yaml)
├── docs/
│   ├── adr/                # Architecture Decision Records
│   └── agents/             # Issue tracker, triage, and domain documentation guides
├── scripts/                # Manifest, Kustomize, and secret-guardrail validation scripts
└── utils/                  # Maintenance and observability verification utilities
```

## Reconciliation Flow

Flux applies `clusters/my-cluster/kustomizations/stages.yaml` in dependency order:

1. `sources` — external Git/Helm/OCI sources
2. `infrastructure` (`dependsOn: sources`) — cluster primitives: Cilium, namespaces, storage, Traefik, Flux Operator
3. `releases` and `secrets` — core platform releases and SOPS-decrypted cluster secrets
4. `traefik-configs`, `cert-manager-configs`, and `rabbitmq-operators` — Traefik CRs, TLS issuers/certificates, and messaging operators
5. `platform-operators` — Longhorn, kube-prometheus-stack, and CNPG (`releases/operators/`)
6. `apps` (timeout `20m0s`) — application workloads with `postBuild` variable substitution from `cluster-settings` and SOPS-backed `cluster-secrets`
7. `flux-private` — **Private Operational Overlay** reconciled from a private GitHub repository with SOPS decryption

> **Cold bootstrap:** Cilium BGP custom resources ship in the same `infrastructure` stage as the Cilium HelmRelease, so the first reconcile may fail until Cilium CRDs exist. This transient error is expected; Flux retries automatically.

## Secrets & Validation

- All tracked secrets live under `clusters/my-cluster/secrets/` with the `*.enc.yaml` suffix and are encrypted with `sops` + `age`.
- Sensitive non-public identifiers are injected at reconciliation time via Flux `postBuild` substitution rather than stored in plaintext manifests.
- Local validation and pre-commit guardrails are provided via [`devenv`](https://devenv.sh/):

```bash
devenv shell -- validate-kustomize
devenv shell -- validate-flux
devenv shell -- validate-utils
devenv shell -- scan-secrets
```

## Documentation

- [clusters/my-cluster/README.md](clusters/my-cluster/README.md) — cluster layout, SOPS workflow, and cold-bootstrap disaster recovery
- [GLOSSARY.md](GLOSSARY.md) — domain vocabulary
- [docs/adr/](docs/adr/) — Architecture Decision Records

## License

Licensed under the [Apache License 2.0](LICENSE).
