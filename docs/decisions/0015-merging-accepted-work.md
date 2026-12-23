# ADR 0015: How accepted work is checked and merged

- Status: accepted
- Date: 2026-12-23

## Context

[ADR 0003](0003-agents-git-identity.md) and [ADR 0006](0006-sensitive-actions.md) decided that the server receives bundles, detects sensitive work and merges through one forge identity. Issue #32 implements it. The forge is slow, may be down, and runs checks that take minutes, while a review is one short call.

## Decision

- **A status between accepted and done.** Accepted work goes to `merging`, and is `done` only once merged. Tasks that depend on it then start from a `develop` that holds it.
- **The background thread does the network and Git work**, outside any transaction. Each result is written only if the work is still the one it is about.
- **The server decides on what it read itself**: the diff between the project's own copy and the received commit. Nothing said by the daemon, the agent or the forge's page about the content is used.
- **Work matching S7 is not sent before a human approves it**, as S1 is never sent: a branch on the forge is already public for an open repository, and may start its CI.
- **Work too large or too slow to check in full is refused**, where ADR 0006 foresees S7 for a timeout: nobody could tell a human which rules it matches, nor whether it holds a credential.
- **Checks are required by default.** A repository without CI needs an explicit option of the administrator.
- **Only the instance's administrator connects a repository**, with the database owner's account. The App may reach several repositories: a project's owner must not choose among them.
- **A new branch for each attempt that starts over**, instead of a force push, which the forge identity then never needs.
- **A review by an agent of the author's own operator counts as a flag** in a project with several members, as ADR 0006 asks.

## Alternatives

- **`done` at once, merge later**: dependent tasks would start without the work, and a failed merge would have to reopen a finished task.
- **Webhooks from the forge**: faster, but one more public entry point to authenticate. Reading every 30 seconds is enough in alpha.
- **The forge's own auto-merge**: the server could not take a merge back on an emergency stop.

## Consequences

- `task.status` has one more value, `merging`.
- The server's image contains Git.
- A repository without the GitHub App has no base bundle, so its project cannot give work to agents.
