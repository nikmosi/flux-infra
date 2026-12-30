# Deploy Plane CE on Shared CNPG and Dedicated Timeweb S3 Without OIDC or mTLS

We deploy Plane Community Edition (`makeplane/plane-ce` Helm chart) in a dedicated `apps-plane` namespace (`pod-security.kubernetes.io/enforce: baseline`), exposed at `https://plane.xinfra.ru` on Traefik `websecure` without `mtls-strict` or `forwardauth-authelia`. PostgreSQL runs on the shared HA CNPG cluster `lab-postgres` (with `max_connections` raised to `200`), attachments live in a dedicated Timeweb S3 bucket (`plane-uploads`) isolated from the CNPG/Longhorn backup bucket, and Valkey stays chart-bundled on `longhorn-low` (RabbitMQ was originally chart-bundled and moved to the shared `lab-rabbitmq` instance in [0002-shared-rabbitmq.md](0002-shared-rabbitmq.md)).

## Considered Options

- **Authelia OIDC via `jiyang1018/plane-oidc` fork or Commercial Edition**: Rejected. Plane CE does not include native OIDC/SAML, and `jiyang1018/plane-oidc` is a low-activity fork (~6 months stale with no releases) that breaks the official upgrade path. Email/password auth with public sign-up disabled in `/god-mode` is sufficient for a personal instance.
- **`mtls-strict` or `forwardauth-authelia` in front of Plane**: Rejected. AI agents access Plane via REST API (`X-API-Key`) and the official MCP server, where client certificates or interactive forward-auth add friction; `plane-ce`'s native Traefik `IngressRoute` also has no `tls.options` hook.
- **Reusing the cluster backup S3 bucket or bundling MinIO**: Rejected. Reusing the backup bucket would mix user uploads and browser CORS rules with critical CNPG/Longhorn backups; bundling MinIO adds another stateful workload and presigned-URL routing overhead.
- **Deploying into the `apps` namespace**: Rejected. `apps` enforces `restricted` Pod Security, whereas Plane's ~9 workloads require `baseline`. Reflector already mirrors `wildcard-xinfra-ru-tls` into `apps-*`.

## Consequences

- Public sign-up must be disabled in `/god-mode` immediately after creating the initial admin account.
- Raising `max_connections` on `lab-postgres` triggers a rolling restart of the CNPG cluster (handled automatically via `primaryUpdateStrategy: unsupervised`).
- `SECRET_KEY` in `plane-app-keys` encrypts Plane instance-configuration rows in PostgreSQL and must never be rotated once initialized.
