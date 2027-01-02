#!/usr/bin/env bash
set -euo pipefail

if (( $# > 0 )); then
  files=("$@")
else
  mapfile -d "" -t files < <(
    find . -type f \( -name '*.yaml' -o -name '*.yml' -o -name 'Kustomization' \) \
      ! -path './.git/*' \
      ! -path './.devenv/*' \
      ! -path './.worktrees/*' \
      ! -path '*/templates/*' \
      -print0 | sort -z
  )
fi

status=0
export SOPS_ENC_RE='^ENC\[[A-Za-z0-9_]+,[^\n\r\]]+\]$'

# Single yq pass per file emitting distinct violation codes:
#   - unencrypted_enc_file: *.enc.yaml/*.enc.yml document lacking sops metadata
#   - secret_generator: Kustomize secretGenerator declaration
#   - plaintext_secret: Secret (top-level or inside List/SecretList) without sops metadata
#   - non_map_secret_payload: SOPS Secret with non-map data/stringData
#   - unencrypted_secret_values: SOPS Secret with unencrypted data/stringData values
#   - sops_last_applied: unencrypted last-applied-configuration annotation in a SOPS file
read -r -d '' yq_expr <<'EOF' || true
select(tag == "!!map")
| . as $doc
| ($doc | has("sops")) as $doc_sops
| [
    (
      $doc
      | select(strenv(IS_ENC_FILE) == "1" and ($doc_sops | not))
      | . = "unencrypted_enc_file"
    ),
    (
      $doc
      | select(
          has("secretGenerator")
          and (.secretGenerator | tag != "!!null")
          and ((.secretGenerator | tag != "!!seq") or (.secretGenerator | length > 0))
        )
      | . = "secret_generator"
    ),
    (
      $doc
      | .. | select(tag == "!!map")
      | select(
          (path | length == 0)
          or (
            (path | all_c(. == "items" or tag == "!!int"))
            and ((parent | parent | tag) == "!!map")
            and (((parent | parent | .kind) == "List") or ((parent | parent | .kind) == "SecretList"))
          )
        )
      | ($doc_sops or has("sops")) as $has_sops
      | (
          (
            select(
              (.kind == "Secret")
              or (
                (path | length > 0)
                and ((parent | parent | .kind) == "SecretList")
                and (.kind != "List")
                and (.kind != "SecretList")
              )
            )
            | (
                (
                  select($has_sops | not)
                  | . = "plaintext_secret"
                ),
                (
                  select($has_sops)
                  | (.data, .stringData)
                  | select(tag != "!!null" and tag != "!!map")
                  | . = "non_map_secret_payload"
                ),
                (
                  select($has_sops)
                  | (.data, .stringData)
                  | select(tag == "!!map")
                  | to_entries | .[]
                  | select(.value | tag != "!!null")
                  | select(.value != "")
                  | select((.value | tag != "!!str") or ((.value | trim | test(strenv(SOPS_ENC_RE))) | not))
                  | . = "unencrypted_secret_values"
                )
              )
          ),
          (
            select($has_sops or strenv(IS_ENC_FILE) == "1")
            | .metadata.annotations
            | select(tag == "!!map")
            | to_entries | .[]
            | select(.key | test("last-applied-configuration"))
            | select((.value | tag != "!!str") or ((.value | trim | test(strenv(SOPS_ENC_RE))) | not))
            | . = "sops_last_applied"
          )
        )
    )
  ] | unique | .[]
EOF

for file in "${files[@]}"; do
  [[ -f "$file" ]] || continue
  [[ "$file" == */templates/* ]] && continue

  if [[ "$file" == *.enc.yaml || "$file" == *.enc.yml ]]; then
    is_enc_file=1
  else
    is_enc_file=0
  fi

  if ! findings="$(IS_ENC_FILE="$is_enc_file" yq eval --no-doc "$yq_expr" "$file")"; then
    echo "ERROR: $file failed YAML parsing" >&2
    status=1
    continue
  fi

  [[ -n "$findings" ]] || continue

  declare -A seen=()
  while IFS= read -r code; do
    [[ -n "$code" ]] || continue
    seen["$code"]=1
  done <<< "$findings"

  if [[ -n "${seen[unencrypted_enc_file]:-}" ]]; then
    echo "ERROR: $file is an *.enc.yaml/*.enc.yml file missing SOPS metadata" >&2
    status=1
  fi
  if [[ -n "${seen[plaintext_secret]:-}" ]]; then
    echo "ERROR: $file contains a plaintext Kubernetes Secret manifest (missing SOPS encryption)" >&2
    status=1
  fi
  if [[ -n "${seen[non_map_secret_payload]:-}" ]]; then
    echo "ERROR: $file contains non-map data/stringData in a SOPS Secret manifest" >&2
    status=1
  fi
  if [[ -n "${seen[unencrypted_secret_values]:-}" ]]; then
    echo "ERROR: $file contains unencrypted data/stringData entries in a SOPS Secret manifest" >&2
    status=1
  fi
  if [[ -n "${seen[sops_last_applied]:-}" ]]; then
    echo "ERROR: $file contains an unencrypted last-applied-configuration annotation inside a SOPS file" >&2
    status=1
  fi
  if [[ -n "${seen[secret_generator]:-}" ]]; then
    echo "ERROR: $file contains a Kustomize secretGenerator declaration" >&2
    status=1
  fi
  unset seen
done

exit "$status"
