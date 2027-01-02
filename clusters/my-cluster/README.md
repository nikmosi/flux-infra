# Flux Cluster — my-cluster

GitOps-репозиторий для Kubernetes-кластера `my-cluster` на `xinfra.ru`.
Управляется через FluxCD v2 с SOPS-шифрованием секретов (age).

## Структура

```
clusters/my-cluster/
├── flux-system/                        # FluxInstance (применяется вручную при cold-bootstrap, далее реконсилируется через корневой kustomization.yaml)
├── infrastructure/                     # Статические ресурсы кластера (cilium, namespaces, storageclasses, traefik, flux-operator)
│   ├── namespaces/                     # Определение namespaces
│   ├── cert-manager/                   # ClusterIssuer + Certificate (Let's Encrypt)
│   ├── rabbitmq-operators/             # Операторы RabbitMQ (cluster + topology)
│   ├── storage/                        # StorageClasses (local-path, longhorn-low; default is chart-provided longhorn)
│   ├── traefik/                        # Traefik HelmRelease
│   ├── traefik-configs/                # Traefik CRDs (Middleware, TLSOption, IngressRoute для Flux Web UI)
│   └── flux-operator.yaml              # Flux Operator (OCIRepository + HelmRelease)
├── sources/                            # Source CRDs (helm-repositories.yaml, git-repositories, image-automation)
├── releases/                           # Базовые инфраструктурные HelmReleases (cert-manager, reflector)
│   ├── operators/                      # Платформенные операторы с CRD (longhorn, kube-prometheus-stack, cnpg)
│   └── apps/                           # HelmRelease приложений, CR операторов, IngressRoutes и единый pvcs.yaml
├── kustomizations/                     # Flux Kustomization CRD (stages.yaml)
└── secrets/                            # SOPS-encrypted secrets (*.enc.yaml)
```

## Порядок применения (depends_on)

1. `sources` — каталог helm-repositories, git-repositories, image-automation
2. `infrastructure` — cilium (BGP CR могут кратковременно падать при cold-bootstrap до появления CRD Cilium — Flux повторяет попытку; включено шифрование inter-node pod-to-pod трафика через WireGuard, `encryption.enabled: true`, `type: wireguard`, UDP `51871`, защищает в том числе LDAP между Authelia, Zot и LLDAP), namespaces, storageclasses, traefik HelmRelease, flux-operator (`dependsOn: sources`, `timeout: 10m0s`)
3. `releases` — cert-manager, reflector (`dependsOn: infrastructure, sources`)
4. `secrets` — SOPS-зашифрованные секреты (`dependsOn: infrastructure`)
5. `traefik-configs` — Traefik Middleware, TLSOption (`mtls-strict`) и IngressRoute для Flux Web UI (`dependsOn: infrastructure, secrets`)
6. `cert-manager-configs` — ClusterIssuer и wildcard certificate (`dependsOn: releases, secrets`)
7. `rabbitmq-operators` — операторы RabbitMQ (`dependsOn: releases`)
8. `platform-operators` — платформенные операторы с CRD: `longhorn`, `kube-prometheus-stack`, `cnpg` (`dependsOn: sources, infrastructure, secrets, cert-manager-configs`, `timeout: 40m0s`)
9. `apps` — HelmRelease приложений, CR операторов и pvcs (`dependsOn: secrets, traefik-configs, cert-manager-configs, rabbitmq-operators, platform-operators`, `timeout: 20m0s`)
10. `flux-private` — приватный оверлей (`dependsOn: sources, apps`)

## Добавление нового HelmRelease

1. Добавить HelmRepository (если нет) в `sources/`
2. Создать HelmRelease в `releases/` или `releases/apps/`
3. Добавить секреты (если нужны) в `secrets/` с суффиксом `.enc.yaml`

## Управление секретами

Секреты шифруются SOPS с age-ключом:

```bash
sops --encrypt --in-place clusters/my-cluster/secrets/my-secret.yaml
```

Трекинг: только файлы с суффиксом `*.enc.yaml` (настроено в `.gitignore`).

## Разработка

```bash
devenv shell        # войти в dev-окружение
kustomize build clusters/my-cluster/infrastructure  # проверить сборку
flux diff kustomization infrastructure              # посмотреть diff
```

## Cold-bootstrap / Disaster Recovery

Критический GitOps-контур (`nikmosi/flux-infra` и `nikmosi/apps-charts`) размещён на GitHub (см. `docs/adr/0004-public-gitops-contour-and-private-overlay.md`), поэтому восстановление кластера с нуля не зависит от внутрикластерного Forgejo.

### Необходимые внешние ключи

Перед запуском на чистом кластере нужны два ключа из внешнего бэкапа:

1. **`sops-age`** — приватный age-ключ (`age.agekey`) для расшифровки SOPS-секретов (`clusters/my-cluster/secrets/*.enc.yaml`).
2. **`flux-system`** — SSH Deploy Key (`identity` и `identity.pub`, права Read/Write) для `ssh://git@github.com/nikmosi/flux-infra.git`.

### Порядок восстановления

1. Создать namespace `flux-system`:

   ```bash
   kubectl create namespace flux-system
   ```

2. Создать стартовые секреты `sops-age` и `flux-system`:

   ```bash
   kubectl create secret generic sops-age \
     --namespace=flux-system \
     --from-file=age.agekey=/path/to/age.agekey

   kubectl create secret generic flux-system \
     --namespace=flux-system \
     --from-file=identity=/path/to/flux-system-deploy-key \
     --from-file=identity.pub=/path/to/flux-system-deploy-key.pub \
     --from-literal=known_hosts="$(ssh-keyscan github.com)"
   ```

3. Установить `flux-operator` из OCI-чарта:

   ```bash
   helm install flux-operator oci://ghcr.io/controlplaneio-fluxcd/charts/flux-operator \
     --namespace flux-system
   ```

4. Применить `FluxInstance`:

   ```bash
   kubectl apply -f clusters/my-cluster/flux-system/flux-instance.yaml
   ```

После этого `FluxInstance` развернёт контроллеры Flux и начнёт синхронизацию `clusters/my-cluster` из `ssh://git@github.com/nikmosi/flux-infra.git` (`refs/heads/main`), возьмёт `flux-system/flux-instance.yaml` под управление GitOps через корневой `clusters/my-cluster/kustomization.yaml`, последовательно применит стадии из `kustomizations/stages.yaml` и автоматически расшифрует все остальные секреты (включая deploy key для `flux-private`).
