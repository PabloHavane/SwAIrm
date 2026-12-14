# 0003 — Agents' Git identity: one forge identity per instance, server-side pushes

## Context

Issue #6: agents must push work and open and merge PRs into `develop`, but a merge into `main` must be impossible for them, enforced by the forge itself and not only by SwAIrm rules. No secret may travel between operators or through the server, and an agent never has more rights than its operator.

Options compared (December 2026):

| | A. Each operator's own access | B. One forge identity per instance (GitHub App) | C. Shared bot account |
|---|---|---|---|
| `main` blocked by the forge | No: humans who merge into `main` can update it, so their agents can too | Yes: a `main` ruleset with "Restrict updates" whose bypass list excludes the App | Yes, same ruleset |
| Traceability | Agent indistinguishable from its operator | Every agent action shows as the App (`…[bot]`); the agent is identified in `audit_event` | Bot visible, operator unknown |
| Revocation | Per operator | Central: uninstall the App; tokens expire after one hour | Rotate a shared secret everywhere |
| Secrets | Stay on the operator's machine | App private key stays on the server | Shared between operators: forbidden |
| Forge terms | Operator responsible for their account | Intended use of Apps | One free machine account per person |

For B, two ways to get an agent's commits to the forge:

- **B1**: the server mints a short-lived token and sends it to the daemon, which pushes. A secret travels through the server, and a compromised agent could push or delete any unprotected branch while the token is valid.
- **B2**: the daemon sends its commits to the server as a Git bundle; the server checks the target branch and pushes with its own credential. No forge credential ever reaches an operator's machine.

GitLab has no equivalent of GitHub Apps, but a project access token creates a bot user that is a member of one project only, with a chosen role, available on the Free tier. Protected branches restrict who can push and merge into `main`. Its token lives up to 365 days by default, so it needs automated rotation.

Sources:
[GitHub App installation authentication](https://docs.github.com/en/enterprise-cloud@latest/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation),
[GitHub rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets),
[GitHub Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service),
[GitLab project access tokens](https://docs.gitlab.com/user/project/settings/project_access_tokens/).

## Decision

Option **B2**.

- Each SwAIrm instance has **one forge identity**: a GitHub App on GitHub, a project access token bot on GitLab, an equivalent to be chosen for Forgejo. Its credential lives **only on the server**.
- The forge identity gets the **least privilege** needed: write access to contents and pull requests on the project repository only, never the GitHub `workflows` permission, so agent work cannot change CI files. On GitLab, the bot has the Developer role, below the Maintainers allowed on `main`. One installation or token per project repository, rotatable.
- The forge forbids it to update `main`: on GitHub, a `main` ruleset with "Restrict updates" whose bypass list holds only Maintainers and Owners; on GitLab, `main` protected with push and merge allowed to Maintainers only. `develop` requires a pull request.
- **Daemons hold no forge credential.** A daemon sends its work as a Git bundle to the server. The server **checks before pushing** that the bundle only updates the task's work branch, and refuses anything else (deny by default). The bundle comes from an untrusted daemon:
  - size and object count are capped;
  - it is fetched into a scratch ref with hooks and repository config disabled, without submodule or LFS handling;
  - the push is fast-forward only: no force, no deletion;
  - commit author and committer are validated against the agent's identity, so an agent cannot impersonate its operator or another agent.
- The server opens PRs and merges into `develop` on behalf of a manager agent, after its own checks. It has no code path that merges into `main`.
- Each push, PR and merge is recorded in `audit_event` with the agent, operator, task and commit SHA.
- Humans keep using their own forge accounts.

## Consequences

- A merge into `main` by an agent is blocked twice: by the server, and by the forge's own branch rules.
- On `develop`, the forge adds only required status checks (CI): the server opens and merges those PRs itself, so its merge checks are the main control there. This is accepted for the alpha.
- A server compromise exposes the forge identity of every project on the instance; scoping each credential to one repository limits the reach of a leak to a project.
- The server holds a high-value secret (the App private key or GitLab token): it is stored outside the database and code, readable only by the server process, and rotated on a schedule (automated on GitLab).
- The server keeps a local clone of each project repository to receive bundles and push: more server-side work and disk for the alpha.
- "The daemon regularly pushes work in progress" now means: the daemon regularly sends bundles, and the server pushes them.
- The forge interface (#32) hides these differences: GitHub first, then GitLab and Forgejo. Rule behavior ("Restrict updates", GitLab protected branches) is checked against the live docs when the connector is written.
- ADR 0001 (Claude Code acting with the owner's account) is unchanged until the platform runs.
