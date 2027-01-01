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
      ! -path './k8s/charts/*' \
      -print0 | sort -z
  )
fi

status=0

for file in "${files[@]}"; do
  [[ -f "$file" ]] || continue
  [[ "$file" == */templates/* || "$file" == k8s/charts/* || "$file" == ./k8s/charts/* ]] && continue

  plaintext_secret="$(
    yq eval-all \
      'select(tag == "!!map" and .kind == "Secret" and (has("sops") | not))' \
      "$file"
  )"
  if [[ -n "$plaintext_secret" ]]; then
    echo "ERROR: $file contains a plaintext Kubernetes Secret manifest (missing SOPS encryption)" >&2
    status=1
  fi

  unencrypted_secret_values="$(
    yq eval-all \
      'select(tag == "!!map" and .kind == "Secret" and has("sops")) | (.data, .stringData) | select(tag == "!!map") | to_entries | .[] | select(.value | tag != "!!null") | select((.value | tostring) != "") | select((.value | tostring) | test("^ENC\\[") | not)' \
      "$file"
  )"
  if [[ -n "$unencrypted_secret_values" ]]; then
    echo "ERROR: $file contains unencrypted data/stringData entries in a SOPS Secret manifest" >&2
    status=1
  fi

  is_sops_filename=0
  if [[ "$file" == *.enc.yaml || "$file" == *.enc.yml ]]; then
    is_sops_filename=1
  fi

  if (( is_sops_filename == 1 )); then
    sops_last_applied="$(
      yq eval-all \
        'select(tag == "!!map") | .metadata.annotations | select(tag == "!!map") | to_entries | .[] | select(.key | test("last-applied-configuration")) | select((.value | tostring) | test("^ENC\\[") | not)' \
        "$file"
    )"
  else
    sops_last_applied="$(
      yq eval-all \
        'select(tag == "!!map" and has("sops")) | .metadata.annotations | select(tag == "!!map") | to_entries | .[] | select(.key | test("last-applied-configuration")) | select((.value | tostring) | test("^ENC\\[") | not)' \
        "$file"
    )"
  fi
  if [[ -n "$sops_last_applied" ]]; then
    echo "ERROR: $file contains an unencrypted last-applied-configuration annotation inside a SOPS file" >&2
    status=1
  fi
done

exit "$status"
