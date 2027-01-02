#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

tmp="$(mktemp --suffix=.yaml)"
trap 'rm -f "$tmp"' EXIT

if (( $# > 0 )); then
  files=("$@")
else
  mapfile -d "" -t files < <(
    find clusters -type f \( -name '*.yaml' -o -name '*.yml' \) \
      ! -path '*/templates/*' \
      ! -path '*/patches/*' \
      ! -name '*.enc.yaml' ! -name '*.enc.yml' -print0 | sort -z
  )
fi

valid_files=()
for file in "${files[@]}"; do
  [[ -f "$file" ]] || continue
  [[ "$file" == */templates/* || "$file" == */patches/* ]] && continue
  [[ "$file" == *.enc.yaml || "$file" == *.enc.yml ]] && continue
  valid_files+=("$file")
done

if (( ${#valid_files[@]} == 0 )); then
  echo "No plain Kubernetes manifests to validate."
  exit 0
fi

yq eval-all \
  'select(tag == "!!map" and has("apiVersion") and has("kind"))' \
  "${valid_files[@]}" > "$tmp"

if ! grep -q '[^[:space:]]' "$tmp"; then
  echo "No plain Kubernetes manifests to validate."
  exit 0
fi

"$script_dir/validate-rendered.sh" "$tmp"
