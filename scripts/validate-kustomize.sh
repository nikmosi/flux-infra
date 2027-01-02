#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

mapfile -d "" -t files < <(
  find clusters -type f \
    \( -name kustomization.yaml -o -name kustomization.yml -o -name Kustomization \) \
    -print0 | sort -z
)

if (( ${#files[@]} == 0 )); then
  echo "No Kustomize overlays to validate."
  exit 0
fi

for file in "${files[@]}"; do
  if [[ "$(yq eval '.kind // ""' "$file" 2>/dev/null || true)" == "Component" ]]; then
    continue
  fi
  directory="$(dirname "$file")"
  echo "==> kustomize build $directory"
  kustomize build "$directory" | "$script_dir/validate-rendered.sh"
done
