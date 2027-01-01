# Flux Infrastructure

Shared vocabulary for the cluster's GitOps repositories, visibility boundaries, and archival lifecycle.

## Language

**Public GitOps Contour**:
The publicly visible declarative cluster state and reusable deployment definitions that form the open baseline of the infrastructure.
_Avoid_: Public repo, main infra, open cluster

**Private Operational Overlay**:
The privately hosted, restricted subset of operational workloads and configuration layered onto the cluster alongside the **Public GitOps Contour**.
_Avoid_: Private repo, secret repo, overlay repo

**Secret Boundary**:
The explicit classification line separating metadata safe to publish in the **Public GitOps Contour** from credentials and sensitive operational identifiers that must remain encrypted or confined to the **Private Operational Overlay**.
_Avoid_: Sanitization list, leak rules, secret policy

**Archive Repository**:
A read-only, privately retained historical snapshot of an infrastructure repository preserved for auditability and historical records rather than active reconciliation.
_Avoid_: Backup repo, old repo, legacy mirror
