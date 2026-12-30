# Issue tracker: Forgejo

Issues and specs for this repo live in Forgejo at `https://git.xinfra.ru/nikmosi/flux-infra` (`owner: "nikmosi"`, `repo: "flux-infra"`).

Use `forgejo_mcp` (authenticated as `Artas` with Write access) for all operations. Fall back to the `tea` CLI (`-r nikmosi/flux-infra`) only when `forgejo_mcp` is unavailable or for local-git helpers such as `tea pr checkout` (note: the default `tea` login `xinfra` uses the human admin account `nikmosi`).

## Conventions

- **Create an issue**: `forgejo_mcp` `create_issue` (`owner: "nikmosi"`, `repo: "flux-infra"`, `title`, `body`, `labels`, `assignees`).
- **Read an issue**: `get_issue_by_index` + `list_issue_comments`.
- **List issues**: `list_repo_issues` with appropriate `state` (`open`/`closed`/`all`) and `labels` filters.
- **Make an issue a sub-issue of a parent**: Forgejo does not have native GitHub sub-issues. Put `Part of #<parent>` at the top of the child body and add `- [ ] #<child>` to a task list in the parent body.
- **Blocking**: Use Forgejo's **native issue dependencies** (enabled on this repo): `add_issue_dependency` / `remove_issue_dependency` / `list_issue_dependencies` / `list_issue_dependents`. If unavailable, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every dependency is closed.
- **Count open blockers**: call `list_issue_dependencies` on the issue and count entries with `state == "open"` (0 means startable).
- **Comment on an issue**: `create_issue_comment`.
- **List / create / apply / remove labels**: `list_repo_labels` (**always pass `include_org_labels: false`** to avoid a `403 read:organization` scope error), `create_repo_label`, `add_issue_labels`, `remove_issue_labels`.
- **Close**: post the explanation with `create_issue_comment`, then `issue_state_change` (`state: "closed"`).

File issues only into `nikmosi/flux-infra`. Never file into `mattpocock/skills` (the repo these skills come from).

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `forgejo_mcp` equivalents:

- **Read a PR**: `get_pull_request_by_index`, `list_issue_comments` / `list_pull_review_comments`, and `get_pull_request_diff`.
- **List open PRs for triage**: `list_repo_pull_requests` (`state: "open"`).
- **Comment / label / close**: `create_issue_comment`, `add_issue_labels` / `remove_issue_labels`, `update_pull_request` (`state: "closed"`).

Forgejo shares one number space across issues and PRs, so a bare `#42` may be either: resolve with `get_pull_request_by_index` and fall back to `get_issue_by_index`.

## When a skill says "publish to the issue tracker"

Create a Forgejo issue in `nikmosi/flux-infra`.

## When a skill says "fetch the relevant ticket"

Read it as in **Read an issue** above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body.
- **Child ticket**: add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: see **Blocking** under Conventions (`add_issue_dependency`).
- **Frontier query**: read the children from the map's task list in map order, fetch each with `get_issue_by_index` + `list_issue_dependencies`, and pick the first open child with no assignee and 0 open dependencies.
- **Claim**: `update_issue` to assign the driving dev, as the session's first write.
- **Resolve**: `create_issue_comment` with the answer, `issue_state_change` (`state: "closed"`), then add a context pointer (gist + link) under the map's `## Decisions so far` heading.
