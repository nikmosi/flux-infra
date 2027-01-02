{
  inputs,
  pkgs,
  ...
}:

let
  crdSchemaLocation = "${inputs.crd-schemas}/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json";
in
{
  packages = [
    pkgs.git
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
    pkgs.shellcheck
    pkgs.k9s
    pkgs.age
    pkgs.sops
    pkgs.kube-score
    pkgs.trivy
    pkgs.uv
    pkgs.nodejs
  ];

  # Decouple devenv:enterTest from devenv:enterShell so `devenv shell` does not run devenv:git-hooks:run on every entry
  tasks."devenv:enterTest".after = pkgs.lib.mkForce [ "devenv:git-hooks:run" ];

  git-hooks.hooks = {
    # core hygiene
    check-added-large-files.enable = true;
    check-merge-conflicts.enable = true;
    end-of-file-fixer.enable = true;
    trim-trailing-whitespace.enable = true;
    detect-private-keys.enable = true;

    # Secret guardrails (plaintext kind: Secret & unencrypted SOPS annotations)
    secret-guardrails = {
      enable = true;
      name = "Secret guardrails";
      entry = "scripts/check-secret-guardrails.sh";
      files = "(\\.ya?ml$|(^|/)Kustomization$)";
      excludes = [ "^.*/templates/" ];
      pass_filenames = true;
    };

    # Nix
    nixfmt.enable = true;

    # Shell
    shellcheck.enable = true;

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
      files = "^(clusters/(.*\\.ya?ml|(.*/)?Kustomization)|utils/verify_observability\\.py)$";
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
      files = "^(utils/(.*\\.py|pyproject\\.toml)|scripts/.*\\.sh|clusters/(.*\\.ya?ml|(.*/)?Kustomization)|\\.github/workflows/.*\\.ya?ml|\\.sops\\.yaml|devenv\\.nix)$";
      pass_filenames = false;
    };

    kustomize-build = {
      enable = true;
      name = "Kustomize build validation";
      entry = "validate-kustomize";
      files = "^clusters/(.*\\.ya?ml|(.*/)?Kustomization)$";
      excludes = [ "^.*\\.enc\\.ya?ml$" ];
      pass_filenames = false;
    };

    # heavy — pre-push только
    trufflehog = {
      enable = true;
      name = "TruffleHog";
      entry = "env TRUFFLEHOG_BIN=${pkgs.trufflehog}/bin/trufflehog scripts/run-trufflehog-pre-push.sh";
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
      export CRD_SCHEMA_LOCATION='${crdSchemaLocation}'
      exec "$DEVENV_ROOT/scripts/validate-rendered.sh" "$@"
    '';

    validate-kubernetes.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"
      export CRD_SCHEMA_LOCATION='${crdSchemaLocation}'
      exec "$DEVENV_ROOT/scripts/validate-kubernetes.sh" "$@"
    '';

    validate-kustomize.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"
      export CRD_SCHEMA_LOCATION='${crdSchemaLocation}'
      exec "$DEVENV_ROOT/scripts/validate-kustomize.sh" "$@"
    '';

    validate-flux.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"
      export CRD_SCHEMA_LOCATION='${crdSchemaLocation}'
      exec "$DEVENV_ROOT/scripts/validate-flux.sh" "$@"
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
      unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_PREFIX
      cd "$DEVENV_ROOT"

      uv run --project utils ruff check utils/
      uv run --project utils mypy utils/
      exec uv run --project utils python3 -m unittest discover -s utils -p 'test_*.py'
    '';

    validate-all.exec = ''
      set -euo pipefail
      cd "$DEVENV_ROOT"

      validate-forgejo-showcase
      validate-utils
      validate-kustomize
      validate-observability
      validate-flux
    '';
  };
}
