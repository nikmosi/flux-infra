#!/usr/bin/env bash
set -euo pipefail

trufflehog_bin="${TRUFFLEHOG_BIN:-trufflehog}"

since_commit=""
upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)"
if [[ -n "$upstream" ]]; then
  since_commit="$(git merge-base HEAD "$upstream" 2>/dev/null || true)"
fi

if [[ -z "$since_commit" ]] && git rev-parse --verify --quiet HEAD~1 >/dev/null 2>&1; then
  since_commit="$(git rev-parse HEAD~1)"
fi

if [[ -n "$since_commit" ]]; then
  exec "$trufflehog_bin" git file://. --since-commit "$since_commit" --fail
fi

exec "$trufflehog_bin" git file://. --fail
