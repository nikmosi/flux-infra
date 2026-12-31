# Coding Standards

Judgement-call rules for code review (mechanical checks belong in `devenv.nix` hooks and CI).

## Documentation & external integrations

- **Smoke-check live integrations**: when a change switches or documents an external integration (issue tracker, CI, registry, Git remote), run one read-only smoke command from the updated documentation against the real target (e.g. `gh issue list`) before marking the change done.
