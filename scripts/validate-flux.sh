#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# 1. Build and validate local Flux Kustomizations (flux build kustomization equivalent)
flux_kustomizations=0
while IFS= read -r -d "" file; do
  while IFS='|' read -r name source_kind source_name path; do
    [[ -n "$name" || -n "$path" ]] || continue

    if [[ -n "$source_name" && "$source_name" != "flux-system" ]]; then
      echo "==> flux build kustomization: ${name:-<unnamed>} ($path) [skipped, external sourceRef: ${source_kind}/${source_name}]"
      continue
    fi

    if [[ -z "$path" ]]; then
      echo "ERROR: Flux Kustomization '${name:-<unnamed>}' ($file) has empty spec.path" >&2
      exit 1
    fi

    full_path="$PWD/${path#./}"
    if [[ ! -d "$full_path" ]]; then
      echo "ERROR: Flux Kustomization '${name:-<unnamed>}' ($file) references missing path: $path" >&2
      exit 1
    fi

    if [[ -f "$full_path/kustomization.yaml" || -f "$full_path/kustomization.yml" || -f "$full_path/Kustomization" ]]; then
      echo "==> flux build kustomization: ${name:-<unnamed>} ($path)"
      kustomize build "$full_path" | "$script_dir/validate-rendered.sh"
    else
      echo "==> flux validate directory: ${name:-<unnamed>} ($path)"
      mapfile -d "" -t stage_files < <(
        find "$full_path" -type f \( -name '*.yaml' -o -name '*.yml' \) \
          ! -path '*/templates/*' \
          ! -path '*/patches/*' \
          ! -name '*.enc.yaml' ! -name '*.enc.yml' -print0 | sort -z
      )
      if (( ${#stage_files[@]} > 0 )); then
        "$script_dir/validate-kubernetes.sh" "${stage_files[@]}"
      fi
    fi

    flux_kustomizations=$((flux_kustomizations + 1))
  done < <(
    yq eval --no-doc '
      select(
        tag == "!!map" and
        .kind == "Kustomization" and
        ((.apiVersion // "") | test("^kustomize\\.toolkit\\.fluxcd\\.io/"))
      ) | [
        (.metadata.name // ""),
        (.spec.sourceRef.kind // ""),
        (.spec.sourceRef.name // ""),
        (.spec.path // "")
      ] | join("|")
    ' "$file"
  )
done < <(
  find clusters -type f \( -name '*.yaml' -o -name '*.yml' \) \
    ! -path '*/templates/*' \
    ! -path '*/patches/*' \
    ! -name '*.enc.yaml' ! -name '*.enc.yml' -print0 | sort -z
)

if (( flux_kustomizations == 0 )); then
  echo "ERROR: No local Flux Kustomization resources found under clusters/." >&2
  exit 1
fi

echo "Validated $flux_kustomizations Flux Kustomization(s)."

# 2. Validate individual Flux CRD files
mapfile -d "" -t files < <(
  grep -rlZ \
    -E '^(apiVersion: (source|kustomize|helm|notification|image)\.toolkit\.fluxcd\.io/|kind: (GitRepository|OCIRepository|Bucket|Kustomization|HelmRelease|Alert|Provider|Receiver|ImageRepository|ImagePolicy|ImageUpdateAutomation)$)' \
    clusters --include='*.yaml' --include='*.yml' || true
)

if (( ${#files[@]} > 0 )); then
  "$script_dir/validate-kubernetes.sh" "${files[@]}"
fi
