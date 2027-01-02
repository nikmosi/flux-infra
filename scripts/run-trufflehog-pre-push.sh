#!/usr/bin/env bash
set -euo pipefail

trufflehog_bin="${TRUFFLEHOG_BIN:-trufflehog}"

since_commit=""
if [[ -n "${PRE_COMMIT_FROM_REF:-}" && "$PRE_COMMIT_FROM_REF" != "0000000000000000000000000000000000000000" ]]; then
  if git rev-parse --verify --quiet "${PRE_COMMIT_FROM_REF}^{commit}" >/dev/null 2>&1; then
    since_commit="$(git merge-base HEAD "${PRE_COMMIT_FROM_REF}^{commit}" 2>/dev/null || true)"
  fi
fi

if [[ -z "$since_commit" ]]; then
  upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)"
  if [[ -n "$upstream" ]]; then
    since_commit="$(git merge-base HEAD "$upstream" 2>/dev/null || true)"
  fi
fi

if [[ -z "$since_commit" ]]; then
  for ref in origin/HEAD origin/main; do
    if git rev-parse --verify --quiet "$ref" >/dev/null 2>&1; then
      since_commit="$(git merge-base HEAD "$ref" 2>/dev/null || true)"
      [[ -n "$since_commit" ]] && break
    fi
  done
fi

if [[ -z "$since_commit" ]] && git rev-parse --verify --quiet HEAD~1 >/dev/null 2>&1; then
  since_commit="$(git rev-parse HEAD~1)"
fi

if [[ -n "$since_commit" ]]; then
  exec "$trufflehog_bin" git file://. --since-commit "$since_commit" --fail
fi

exec "$trufflehog_bin" git file://. --fail
