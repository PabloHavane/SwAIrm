# 0006 — Sensitive actions: server-detected, human-approved, never lowered

## Context

The scoping document requires human approval for "any action marked sensitive (list to be defined)" and makes it a mandatory escalation, triggered by the server rather than left to the agent. Issue #9 asks for that list, with a reason for each item, defaulting to approval when unsure.

In the alpha an agent acts only through MCP tools, and its work reaches the platform only as a Git bundle (ADR 0003, ADR 0005). A sensitive action can therefore come from the content of a deliverable, from a human who marks a task, or from an agent that asks. A rule left to an agent's own declaration would fail open: a compromised or prompt-injected agent would simply not declare it.

## Decision

### Three classes of action

| Class | Effect | Examples |
|---|---|---|
| **Forbidden** | The server refuses; no approval can unlock it. | Push outside the task's work branch, force-push, branch deletion, merge into `main` (ADR 0003); a reviewer accepting its own deliverable; merge into `develop` with failing CI; a deliverable that contains a detected secret (approving it would publish it); the secret scan is part of the server's bundle checks (#24, #32). |
| **Sensitive** | Human approval (`approval.kind = sensitive_action`) before the work reaches `develop`. | Rules S1 to S9 below, human marking, reviewer escalation. |
| **Allowed and audited** | Proceeds; recorded in `audit_event`. | Everything else. |

When the class cannot be determined, the action is sensitive (rule S7), never allowed.

### Two levels of detection

1. **Server (mandatory).** The server analyses every deliverable's diff and applies the rules below, whatever the reviewer decides. A match marks the task sensitive.
2. **Reviewer (discretionary).** The reviewing manager or director may hold any deliverable it judges risky and escalate it (`request_approval`), even when no rule matched. A human (Owner or Maintainer) may also mark a task sensitive, when approving the plan or later.

Sensitivity **can only be raised**. No agent can unmark a task, and the default rules cannot be disabled or narrowed in the alpha. Narrowing them would weaken security: if it is ever allowed, it will be explicit, documented and restricted to Owners.

### Default rules (server-side; in the alpha they cannot be removed or narrowed, projects may only add patterns through S6)

A deliverable is sensitive when it:

| Rule | Matches | Reason |
|---|---|---|
| **S1** | CI/CD or automation config (`.github/`, `.gitlab-ci.yml`, `.forgejo/`, `.woodpecker/`…) | Could exfiltrate CI secrets or bypass checks. The forge identity has no `workflows` permission (ADR 0003): the server **does not push** the deliverable; it keeps the bundle and escalates; the approval request carries the patch, and a human applies it with their own forge account and closes the task. The approval is bound to the bundle's commit SHA; details are left to #30. |
| **S2** | Dependency manifests and lockfiles (`pyproject.toml`, `uv.lock`, `package.json`, `go.mod`…) | Supply chain: typosquatting, malicious or unpinned packages. |
| **S3** | Agent instruction files (`CLAUDE.md`, `AGENTS.md`, `.claude/`, `.mcp.json`, prompt files) | Persistent prompt injection: an agent could program the agents that come after it. |
| **S4** | License and legal files (`LICENSE`, `NOTICE`, license headers) | AGPL-3.0 compliance and contributors' rights. |
| **S5** | Binary or non-diffable files, symlinks, executable-bit changes | Cannot be reviewed, or point outside the repository. |
| **S6** | Path patterns declared by the project | Keeps the core domain-agnostic: S1 to S5 and S8 to S9 are defaults for software projects, and each project adds its own (for SwAIrm itself: security code, daemon, migrations, `docs/decisions/`). Only Owners and Maintainers manage the patterns; they can add, not remove defaults. |
| **S7** | A deliverable that cannot be analysed (error, timeout, unexpected format) | Fail closed. |
| **S8** | Quality-check configuration (test and lint config, pre-commit hooks, `.gitattributes`, `.gitmodules`, `CODEOWNERS`), and any file a CI workflow executes or loads (scripts, `Makefile`, task-runner config), resolved from the workflow files; a reference that cannot be resolved falls under S7 | An agent could weaken the checks first, then land a bad change unnoticed; changing what CI runs is changing CI without touching S1 paths. |
| **S9** | Build and deployment files (`Dockerfile`, `docker-compose.yml`, install scripts) | Change the privileges and surface of the deployed instance. |

Matching resists simple bypasses: a renamed file is checked under its old and new path, and paths are compared case-insensitively after Unicode normalization (so `.GitHub/` matches S1).

### Review and approval flow

- **Not sensitive**: the manager reviews and merges into `develop`; the task is `done`. Merging `develop` into `main` stays a separate human approval.
- **Sensitive**: after the manager accepts, the task goes to `awaiting_approval` and **nothing merges into `develop`** until an Owner or Maintainer approves. The server then performs the merge (except S1, applied by a human).
- **Refusal**: the task goes back to `ready` with the approver's comment, or is cancelled by a human. The work stays on its work branch.
- **Self-review and collusion**: the reviewer must be a different agent from the author (forbidden otherwise). In a project with more than one operator, a review by an agent of the author's own operator makes the task sensitive.
- **Self-approval**: an operator may approve their own agent's sensitive deliverable only when the project has no other Owner or Maintainer.
- **Approval is bound to the diff's commit SHA**: any new commit after approval voids it.
- **The approval request shows** the rules that matched and the server's diff analysis, separate from the agent's justification, which is displayed as untrusted text.
- **No implicit approval**: an expired `approval_timeout` never approves.
- **Emergency stop is never subject to approval.** Pending requests of a stopped agent are cancelled, and an approval already granted is not executed after the stop.
- **Audit**: each decision records the matched rules, the commit SHA, the approval id and the human who decided.

### Out of this list

- Merge into `main`, plan, reorganizations and members: they have their own `approval.kind`.
- Cancelling tasks, changing the goal, deleting anything, changing human roles: human-only, no MCP tool exists.
- Large diffs and mass deletions: the principle is accepted, but thresholds are default values (#10).
- Tasks created outside the approved plan: a scope change, handled as a mandatory escalation (#29).
- Message and wake-up floods: quotas and rate limiting.
- The daemon's local policy (#23) is a separate layer (defense in depth) and may add its own "confirm locally" paths; it does not replace this list.

## Consequences

- An agent cannot avoid approval by not declaring an action: detection is deterministic and server-side.
- Some routine changes (a dependency bump) need a human; this friction is accepted for the alpha and keeps the list short and machine-checkable, so humans do not approve without reading.
- Residual risk: a change split into many small harmless-looking PRs ("salami") is not caught by path rules. The reviewer's discretionary escalation and the human review of `develop` before `main` cover it.
- The approval flow (#30), escalations (#29), the approval queue UI (#34), the daemon policy (#23) and the GitHub connector (#32) implement this decision; their tests include one case per rule and per bypass, an analyser error that yields "sensitive", a deliverable with a secret that is refused, a commit after approval, an emergency stop with a pending approval, and an expired timeout.
- Public security docs (#14) take this list over.
