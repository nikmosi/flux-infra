{
  inputs,
  pkgs,
  ...
}:

{
  packages = [
    pkgs.git
    pkgs.nushell
    pkgs.trufflehog
    pkgs.kubectl
    pkgs.kubernetes-helm
    pkgs.kustomize
    pkgs.kubeconform
    pkgs.kubernetes-validate
    pkgs.yamllint
    pkgs.yq-go
    pkgs.fluxcd
    pkgs.nixfmt
    pkgs.kind
    pkgs.k9s
    pkgs.age
    pkgs.sops
    pkgs.kube-score
    pkgs.trivy
    pkgs.uv
    pkgs.nodejs
  ];

  git-hooks.hooks = {
    # core hygiene
    check-added-large-files.enable = true;
    check-merge-conflicts.enable = true;
    end-of-file-fixer.enable = true;
    trim-trailing-whitespace.enable = true;
    detect-private-keys.enable = true;

    # Nix
    nixfmt.enable = true;

    # YAML
    yamllint = {
      enable = true;
      excludes = [ "^.*\\.enc\\.ya?ml$" ];
      settings = {
        strict = true;
        # единый источник правил: nvim-lint тоже подхватывает .yamllint из корня
        configPath = ".yamllint";
      };
    };

    # Kubernetes/Flux
    kubernetes-manifests = {
      enable = true;
      name = "Kubernetes manifests";
      entry = "validate-kubernetes";
      files = "^clusters/.*\\.ya?ml$";
      excludes = [ "^.*\\.enc\\.ya?ml$" ];
      pass_filenames = true;
    };

    observability-manifests = {
      enable = true;
      name = "Observability manifests";
      entry = "validate-observability";
      files = "^(clusters/my-cluster/releases/apps/.*\\.ya?ml|utils/(private-workload|verify_observability)\\.py)$";
      excludes = [ "^.*\\.enc\\.ya?ml$" ];
      pass_filenames = false;
    };

    forgejo-showcase = {
      enable = true;
      name = "Forgejo showcase JS tests";
      entry = "validate-forgejo-showcase";
      files = "^(clusters/my-cluster/releases/apps/templates/forgejo/home\\.tmpl|utils/test_forgejo_showcase\\.mjs)$";
      pass_filenames = false;
    };

    python-utils = {
      enable = true;
      name = "Python utils lint, typecheck & tests";
      entry = "validate-utils";
      files = "^utils/(.*\\.py|pyproject\\.toml)$";
      pass_filenames = false;
    };

    kustomize-build = {
      enable = true;
      name = "Kustomize build validation";
      entry = "validate-kustomize";
      files = "^clusters/.*/(kustomization\\.ya?ml|(patches|mcp)/.*\\.ya?ml)$";
      pass_filenames = false;
    };

    # heavy — pre-push только
    trufflehog = {
      enable = true;
      name = "TruffleHog";
      entry = "${pkgs.trufflehog}/bin/trufflehog git file://. --since-commit HEAD~1 --fail";
      pass_filenames = false;
      stages = [ "pre-push" ];
    };
  };
  scripts = {

    scan-secrets.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      exec trufflehog multi-scan \
        --config "$DEVENV_ROOT/.trufflehog.yaml" \
        --results=verified,unknown,unverified \
        --fail
    '';

    validate-rendered.exec = ''
      set -euo pipefail

      tmp="$(mktemp --suffix=.yaml)"
      trap 'rm -f "$tmp"' EXIT

      if (( $# > 0 )); then
        cat "$@" > "$tmp"
      else
        cat > "$tmp"
      fi

      kubernetes-validate --strict --quiet "$tmp"

      kubeconform \
        -strict \
        -summary \
        -ignore-missing-schemas \
        -schema-location '${inputs.crd-schemas}/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
        "$tmp"
    '';

    validate-kubernetes.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      tmp="$(mktemp)"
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

      resources=0
      for file in "''${files[@]}"; do
        [[ -f "$file" ]] || continue
        [[ "$file" == */templates/* || "$file" == */patches/* ]] && continue

        rendered="$(yq eval-all \
          'select(tag == "!!map" and has("apiVersion") and has("kind"))' \
          "$file")"

        if [[ -n "$rendered" ]]; then
          printf '%s\n---\n' "$rendered" >> "$tmp"
          resources=$((resources + 1))
        fi
      done

      if (( resources == 0 )); then
        echo "No plain Kubernetes manifests to validate."
        exit 0
      fi

      validate-rendered "$tmp"
    '';

    validate-kustomize.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      mapfile -d "" -t files < <(
        find clusters -type f \
          \( -name kustomization.yaml -o -name kustomization.yml -o -name Kustomization \) \
          -print0 | sort -z
      )

      if (( ''${#files[@]} == 0 )); then
        echo "No Kustomize overlays to validate."
        exit 0
      fi

      for file in "''${files[@]}"; do
        directory="$(dirname "$file")"
        echo "==> kustomize build $directory"
        kustomize build "$directory" | validate-rendered
      done
    '';

    validate-flux.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      # 1. Build and validate Flux Kustomizations (flux build kustomization equivalent)
      flux_kustomizations=0
      while IFS= read -r -d "" file; do
        kind=$(yq eval '.kind // ""' "$file")
        api=$(yq eval '.apiVersion // ""' "$file")
        if [[ "$kind" == Kustomization && "$api" == kustomize.toolkit.fluxcd.io/* ]]; then
          path=$(yq eval '.spec.path // ""' "$file")
          if [[ -n "$path" ]]; then
            full_path="$DEVENV_ROOT/$path"
            if [[ -d "$full_path" ]]; then
              if [[ -f "$full_path/kustomization.yaml" || -f "$full_path/kustomization.yml" || -f "$full_path/Kustomization" ]]; then
                echo "==> flux build kustomization: $path"
                kustomize build "$full_path" | validate-rendered
                flux_kustomizations=$((flux_kustomizations + 1))
              else
                echo "==> flux build kustomization: $path (skipped, no kustomization file)"
              fi
            fi
          fi
        fi
      done < <(
        grep -rlZ 'kustomize\.toolkit\.fluxcd\.io' clusters --include='*.yaml' --include='*.yml' || true
      )
      echo "Validated $flux_kustomizations Flux Kustomization(s)."

      # 2. Validate individual Flux CRD files
      mapfile -d "" -t files < <(
        grep -rlZ \
          -E '^(apiVersion: (source|kustomize|helm|notification|image)\.toolkit\.fluxcd\.io/|kind: (GitRepository|OCIRepository|Bucket|Kustomization|HelmRelease|Alert|Provider|Receiver|ImageRepository|ImagePolicy|ImageUpdateAutomation)$)' \
          clusters --include='*.yaml' --include='*.yml' || true
      )

      if (( ''${#files[@]} > 0 )); then
        validate-kubernetes "''${files[@]}"
      fi
    '';

    scan-iac.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      trivy config --severity HIGH,CRITICAL clusters/
    '';

    validate-observability.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      exec uv run --project utils python3 utils/verify_observability.py
    '';

    validate-forgejo-showcase.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      exec node --test utils/test_forgejo_showcase.mjs
    '';

    validate-utils.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      uv run --project utils ruff check utils/
      uv run --project utils mypy utils/
      exec uv run --project utils python3 -m unittest discover -s utils -p 'test_*.py'
    '';
  };
}
