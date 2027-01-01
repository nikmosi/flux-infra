#!/usr/bin/env bash
set -euo pipefail

if (( $# > 0 )); then
  files=("$@")
else
  mapfile -d "" -t files < <(
    find . -type f \( -name '*.yaml' -o -name '*.yml' \) \
      ! -path './.git/*' \
      ! -path './.devenv/*' \
      ! -path './.worktrees/*' \
      ! -path '*/templates/*' \
      -print0 | sort -z
  )
fi

status=0
readonly sops_enc_re='^ENC\\[[A-Za-z0-9_]+,[^\\n\\r\\]]+\\]$'

for file in "${files[@]}"; do
  [[ -f "$file" ]] || continue
  [[ "$file" == */templates/* ]] && continue

  plaintext_secret="$(
    yq eval-all \
      'select(tag == "!!map" and .kind == "Secret" and (has("sops") | not))' \
      "$file"
  )"
  if [[ -n "$plaintext_secret" ]]; then
    echo "ERROR: $file contains a plaintext Kubernetes Secret manifest (missing SOPS encryption)" >&2
    status=1
  fi

  non_map_secret_payload="$(
    yq eval-all \
      'select(tag == "!!map" and .kind == "Secret" and has("sops")) | (.data, .stringData) | select(tag != "!!null" and tag != "!!map") | tag' \
      "$file"
  )"
  if [[ -n "$non_map_secret_payload" ]]; then
    echo "ERROR: $file contains non-map data/stringData in a SOPS Secret manifest" >&2
    status=1
  fi

  unencrypted_secret_values="$(
    yq eval-all \
      "select(tag == \"!!map\" and .kind == \"Secret\" and has(\"sops\")) | (.data, .stringData) | select(tag == \"!!map\") | to_entries | .[] | select(.value | tag != \"!!null\") | select(.value != \"\") | select((.value | tag != \"!!str\") or ((.value | trim | test(\"${sops_enc_re}\")) | not))" \
      "$file"
  )"
  if [[ -n "$unencrypted_secret_values" ]]; then
    echo "ERROR: $file contains unencrypted data/stringData entries in a SOPS Secret manifest" >&2
    status=1
  fi

  doc_filter='tag == "!!map" and has("sops")'
  if [[ "$file" == *.enc.yaml || "$file" == *.enc.yml ]]; then
    doc_filter='tag == "!!map"'
  fi

  sops_last_applied="$(
    yq eval-all \
      "select(${doc_filter}) | .metadata.annotations | select(tag == \"!!map\") | to_entries | .[] | select(.key | test(\"last-applied-configuration\")) | select((.value | tag != \"!!str\") or ((.value | trim | test(\"${sops_enc_re}\")) | not))" \
      "$file"
  )"
  if [[ -n "$sops_last_applied" ]]; then
    echo "ERROR: $file contains an unencrypted last-applied-configuration annotation inside a SOPS file" >&2
    status=1
  fi
done

exit "$status"
