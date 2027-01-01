# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to the actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                  |
| -------------------------- | -------------------- | ---------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue  |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent  |
| `ready-for-human`          | `ready-for-human`    | Requires human execution or human-in-the-loop approval (not safe for an AFK agent) |
| `wontfix`                  | `wontfix`            | Will not be actioned                     |

> **AFK vs. human-in-the-loop:** Use `ready-for-human` not only when an agent physically cannot perform a task (e.g., rotating external cloud/VPN credentials), but also when an agent *can* run most CLI steps yet the task crosses an irreversible or elevated-privilege gate (e.g., `delete_repo`, public repository cutover, or GitHub App UI settings) that must run interactively with a human present.

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table.

Edit the "Label in our tracker" column to match whatever vocabulary you actually use.
