#!/usr/bin/env bash
set -euo pipefail

default_crd_schema="https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
crd_schema_location="${CRD_SCHEMA_LOCATION:-$default_crd_schema}"
kubeconform_cache_dir="${KUBECONFORM_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-${TMPDIR:-/tmp}}/.cache}/kubeconform}"
mkdir -p "$kubeconform_cache_dir"

tmp="$(mktemp --suffix=.yaml)"
trap 'rm -f "$tmp"' EXIT

if (( $# > 0 )); then
  for file in "$@"; do
    cat "$file" >> "$tmp"
    printf '\n---\n' >> "$tmp"
  done
else
  cat > "$tmp"
fi

kubernetes-validate --strict --quiet "$tmp"

kubeconform \
  -strict \
  -summary \
  -ignore-missing-schemas \
  -cache "$kubeconform_cache_dir" \
  -schema-location "$crd_schema_location" \
  "$tmp"
