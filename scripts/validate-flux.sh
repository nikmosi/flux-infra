#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

find_plain_yaml_files() {
  local dir="$1"
  find "$dir" -type f \( -name '*.yaml' -o -name '*.yml' \) \
    ! -path '*/templates/*' \
    ! -path '*/patches/*' \
    ! -name '*.enc.yaml' ! -name '*.enc.yml' -print0 | sort -z
}

# Build and validate local Flux Kustomizations (flux build kustomization equivalent)
flux_kustomizations=0
mapfile -d "" -t plain_files < <(find_plain_yaml_files clusters)
kustomization_rows=""
if (( ${#plain_files[@]} > 0 )); then
  kustomization_rows="$(
    yq eval --no-doc '
      select(
        tag == "!!map" and
        .kind == "Kustomization" and
        ((.apiVersion // "") | test("^kustomize\\.toolkit\\.fluxcd\\.io/"))
      ) | [
        filename,
        (.metadata.name // ""),
        (.spec.sourceRef.kind // ""),
        (.spec.sourceRef.name // ""),
        (.spec.path // "")
      ] | join("|")
    ' "${plain_files[@]}"
  )"
fi

declare -A validated_overlays=()
while IFS= read -r row; do
  [[ -n "$row" ]] || continue
  IFS='|' read -r file name source_kind source_name path <<< "$row"

  effective_source_kind="${source_kind:-GitRepository}"
  if [[ "$effective_source_kind" != "GitRepository" || ( -n "$source_name" && "$source_name" != "flux-system" ) ]]; then
    echo "==> flux build kustomization: ${name:-<unnamed>} ($path) [skipped, external sourceRef: ${effective_source_kind}/${source_name}]"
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
    canonical_path="$(cd -- "$full_path" && pwd -P)"
    if [[ -n "${validated_overlays[$canonical_path]:-}" ]]; then
      echo "==> flux build kustomization: ${name:-<unnamed>} ($path) [skipped, already validated]"
    else
      echo "==> flux build kustomization: ${name:-<unnamed>} ($path)"
      kustomize build "$full_path" | "$script_dir/validate-rendered.sh"
      validated_overlays["$canonical_path"]=1
    fi
  else
    echo "==> flux validate directory: ${name:-<unnamed>} ($path)"
    mapfile -d "" -t stage_files < <(find_plain_yaml_files "$full_path")
    if (( ${#stage_files[@]} > 0 )); then
      "$script_dir/validate-kubernetes.sh" "${stage_files[@]}"
    fi
  fi

  flux_kustomizations=$((flux_kustomizations + 1))
done <<< "$kustomization_rows"

if (( flux_kustomizations == 0 )); then
  echo "ERROR: No local Flux Kustomization resources found under clusters/." >&2
  exit 1
fi

echo "Validated $flux_kustomizations Flux Kustomization(s)."
