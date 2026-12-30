# Deploy Shared Single-Node RabbitMQ in `messaging` via Official Operators

We run a single shared RabbitMQ instance (`lab-rabbitmq`, 1 replica, `rabbitmq:4.1-management`, `2Gi` PVC on `longhorn-low`, `100m–500m` CPU, `384Mi–512Mi` RAM, `vm_memory_high_watermark.relative = 0.7`, `disk_free_limit.absolute = 500MB`, `deprecated_features.permit.transient_nonexcl_queues = true` for Plane's Celery workers) in a dedicated `messaging` namespace using the official upstream **RabbitMQ Cluster Operator** and **Messaging Topology Operator** manifests (pinned release versions, webhooks via `cert-manager`). The primary goal is saving cluster memory and CPU across workloads (`plane`, `twitch-sub-bot`, and future apps) while preserving strong multi-tenant isolation through per-app `Vhost`, `User` (credentials imported from SOPS-encrypted Secrets labeled `rabbitmq.com/topology-operator: "true"`), and vhost-scoped `Permission` resources over plain in-cluster AMQP (`5672`). Prometheus scraping (`rabbitmq_prometheus`) is enabled without PVC backups, and the Management UI is exposed at `https://rabbitmq.xinfra.ru` via Traefik `IngressRoute` behind `mtls-strict` (matching Longhorn, with `messaging` added to Reflector for `wildcard-xinfra-ru-tls`).

## Considered Options

- **Keep RabbitMQ chart-bundled per app (like Valkey)**: Rejected. Each RabbitMQ BEAM VM consumes ~256–512Mi RAM even when mostly idle, whereas RabbitMQ natively supports strong vhost/user isolation. Valkey remains chart-bundled because it is lightweight and has weaker multi-tenant isolation.
- **3-node HA RabbitMQ cluster (like `lab-postgres`)**: Rejected. Three replicas (~1–1.5Gi RAM and 3 PVCs) would consume more resources than two separate chart-bundled instances, defeating the resource-saving goal; current consumers tolerate brief broker restarts.
- **Standalone StatefulSet with `definitions.json` (no operators)**: Rejected. Avoids ~100–150Mi operator overhead, but `load_definitions` only runs at startup and does not declaratively reconcile or prune tenants without pod restarts.
- **Bitnami OCI Helm chart**: Rejected. Free Bitnami images moved to `bitnamilegacy` / paid Secure Images; official upstream operator manifests pull `ghcr.io/rabbitmq/*` and official `rabbitmq` images directly.
- **Deploy into the `database` namespace**: Rejected. Keeps `database` strictly scoped to relational databases and avoids blurring namespace boundaries.
- **Expose Management UI behind `mtls-strict` + `forwardauth-authelia` (like Flux UI) or keep port-forward only**: Rejected. Client certificate verification (`mtls-strict`) plus RabbitMQ's built-in admin login avoids double authentication while keeping the UI accessible when needed.

## Consequences

- Single-replica topology means brief AMQP downtime during RabbitMQ upgrades or node drains; PVC backups are omitted because topology is declarative in Git and current app queues are ephemeral.
- `Messaging Topology Operator` v1.20+ only watches Secrets labeled `rabbitmq.com/topology-operator: "true"` and re-syncs `importCredentialsSecret` changes automatically; rotating a tenant password still requires updating both the broker-side Secret in `messaging` and the consumer's `AMQP_URL`/`RABBITMQ_URL` Secret.
- `twitch-sub-bot` switches to `rabbitmq.enabled: false` and `rabbitmq.existingSecret: "twitch-bot-creds"`, storing `RABBITMQ_URL` inside the existing SOPS-encrypted `twitch-bot-creds` secret (mounted via `envFrom`) to avoid plaintext credentials in its ConfigMap without modifying the external chart.
- Supersedes the chart-bundled RabbitMQ part of [0001-plane-deployment.md](0001-plane-deployment.md).
