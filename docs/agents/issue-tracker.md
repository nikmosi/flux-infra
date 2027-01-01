# Issue tracker: GitHub

Issues, specs, and pull requests for this repo live on GitHub at `https://github.com/nikmosi/flux-infra` (`nikmosi/flux-infra`).

Use the `gh` CLI (`gh -R nikmosi/flux-infra ...`, or bare `gh ...` inside this repo where `origin` points to `git@github.com:nikmosi/flux-infra.git`) for all operations.

> **Scope note:** Non-critical application repositories (`forgejo-describer`, `qinping-air-monitor`, `twitch-sub-bot`, `gloria`) remain hosted on in-cluster Forgejo (`https://git.xinfra.ru`, via `forgejo_mcp`; for endpoints not in `forgejo_mcp` such as `mirror-sync`, use `tea api ...`). Historical `flux-infra` issues/PRs live in the read-only `nikmosi/flux-infra-archive` repo on Forgejo. Do **not** push `flux-infra` changes or open `flux-infra` PRs against in-cluster Forgejo (see `docs/adr/0003-github-primary-gitops-source.md`).

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..." --label "..."`
- **Read an issue**: `gh issue view <n> --comments` (or `--json number,title,body,state,labels,assignees,comments`).
- **List issues**: `gh issue list --state open|closed|all --label "..."`
- **Make an issue a sub-issue of a parent**: Put `Part of #<parent>` at the top of the child body and add `- [ ] #<child>` to a task list in the parent body.
- **Blocking**: Put `Blocked by: #<n>, #<n>` at the top of the child body. A ticket is unblocked when every blocker is closed.
- **Count open blockers**: inspect each blocker in `Blocked by:` with `gh issue view <n> --json state` and count entries with `state == "OPEN"` (0 means startable).
- **Comment on an issue**: `gh issue comment <n> --body "..."`
- **List / create / apply / remove labels**: `gh label list`, `gh label create ...`, `gh issue edit <n> --add-label ...` / `--remove-label ...`
- **Close**: `gh issue close <n> --comment "..."`

File issues only into `nikmosi/flux-infra`. Never file into `mattpocock/skills` (the repo these skills come from).

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <n> --comments` and `gh pr diff <n>`.
- **List open PRs for triage**: `gh pr list --state open`.
- **Comment / label / close**: `gh pr comment <n> --body "..."`, `gh pr edit <n> --add-label ...` / `--remove-label ...`, `gh pr close <n> --comment "..."`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either: check with `gh pr view 42` and fall back to `gh issue view 42`.

## When a skill says "publish to the issue tracker"

Create a GitHub issue in `nikmosi/flux-infra` via `gh issue create`.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## When `/implement #<n>` finishes

When all commits for `#<n>` are landed on `main` and `/code-review` passes with no open fixes, close the issue with `gh issue close <n> --comment "<commits + verification summary>"`. If working on a feature branch/PR, leave it open and include `Closes #<n>` in the PR body.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body.
- **Child ticket**: add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: see **Blocking** under Conventions (`Blocked by: #<n>`).
- **Frontier query**: read the children from the map's task list in map order, fetch each with `gh issue view <n> --json state,assignees,body`, check any `Blocked by:` references, and pick the first open child with no assignee and 0 open blockers.
- **Claim**: `gh issue edit <n> --add-assignee @me` as the session's first write.
- **Resolve**: `gh issue close <n> --comment "..."` with the answer, then add a context pointer (gist + link) under the map's `## Decisions so far` heading.
