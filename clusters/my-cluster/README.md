# Flux Cluster — my-cluster

GitOps-репозиторий для Kubernetes-кластера `my-cluster` на `xinfra.ru`.
Управляется через FluxCD v2 с SOPS-шифрованием секретов (age).

## Структура

```
clusters/my-cluster/
├── flux-system/                        # Bootstrap Flux (не редактировать)
├── infrastructure/                     # Статические ресурсы кластера (namespaces, middlewares, storageclasses, traefik, flux-operator)
│   ├── namespaces/                     # Определение namespaces и middlewares
│   ├── cert-manager/                   # ClusterIssuer + Certificate (Let's Encrypt)
│   ├── storage/                        # StorageClasses (local-path, longhorn-low)
│   ├── traefik/                        # Traefik HelmRelease и TLSOption
│   └── flux-operator.yaml              # Flux Operator (Source, HelmRelease, Ingress)
├── sources/                            # Source CRDs (helm-repositories.yaml, git-repositories, image-automation)
├── releases/                           # Базовые инфраструктурные HelmReleases (cert-manager, reflector)
│   └── apps/                           # HelmRelease приложений, IngressRoutes и единый pvcs.yaml
├── kustomizations/                     # Flux Kustomization CRD (stages.yaml)
└── secrets/                            # SOPS-encrypted secrets (*.enc.yaml)
```

## Порядок применения (depends_on)

1. `infrastructure` — namespaces, middlewares, storageclasses, traefik, flux-operator
2. `sources` — каталог helm-repositories, git-repositories, image-automation
3. `releases` — cert-manager, reflector (depends_on: infrastructure, sources)
4. `secrets` — SOPS-зашифрованные секреты (depends_on: infrastructure)
5. `cert-manager-configs` — ClusterIssuer и wildcard certificate (depends_on: releases, secrets)
6. `apps` — HelmRelease приложений и pvcs (depends_on: cert-manager-configs)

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

Критический GitOps-контур (`nikmosi/flux-infra` и `nikmosi/apps-charts`) размещён в приватных репозиториях на GitHub (см. `docs/adr/0003-github-primary-gitops-source.md`), поэтому восстановление кластера с нуля не зависит от внутрикластерного Forgejo.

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

После этого `FluxInstance` развернёт контроллеры Flux и начнёт синхронизацию `clusters/my-cluster` из `ssh://git@github.com/nikmosi/flux-infra.git` (`refs/heads/main`), последовательно применит стадии из `kustomizations/stages.yaml` и автоматически расшифрует все остальные секреты (включая deploy key для `apps-charts`).
