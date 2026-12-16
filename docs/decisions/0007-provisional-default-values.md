# 0007 — Provisional default values and the failure escalation ladder

## Context

The scoping document leaves several values open, "to be set by observing the alpha": attempts, cumulative failures, wake quotas, team size, hierarchy depth. It sets `approval_timeout` to 24 h. ADR 0006 deferred the large-diff thresholds here. Issue #10 asks for provisional defaults, all configurable per project.

The scoping document also escalates a task to a human as soon as its cumulative failures reach the threshold. In a large project with many tasks, this would flood the humans with escalations an agent higher up could handle.

## Decision

### Project defaults (configurable per project)

| Parameter | Default | Meaning |
|---|---|---|
| `max_attempts` | 3 | Consecutive failures before a task goes to `failed`; its manager then retries, splits or escalates. |
| `max_failures` | 6 | Cumulative failures over a task's life, never reset, that trigger the escalation to the next agent up (see the ladder below). |
| `max_failures_human` | 9 | Cumulative failures that trigger the mandatory escalation to a human. |
| `wake_quota` | 6 per hour per agent | Wakes an agent may cause to its direct superior. Requests beyond the quota are queued, never dropped, and delivered at the next allowed wake. |
| `wake_grouping_window` | 2 min | Close wake requests to the same agent are grouped into one wake. |
| `fallback_wake_interval` | 30 min | Periodic wake of the director and managers, only when no event woke them in that interval, to detect stuck tasks or silent agents. |
| `max_direct_reports` | 5 | Direct reports per manager; beyond it the server refuses new assignments and a reorganization is needed. |
| `max_depth` | 3 | Reporting links between a worker and the director (director → manager → sub-manager → worker). |
| `approval_timeout` | 24 h | From the scoping document: after it, a maintainer may take over a pending approval. It never approves anything by itself (ADR 0006). |
| `large_diff_lines` | 1,000 | A deliverable with more changed lines is sensitive (ADR 0006). |
| `large_diff_deleted_files` | 20 | A deliverable that deletes more files is sensitive (ADR 0006). |

- Only Owners and Maintainers change these values; every change is recorded in `audit_event`.
- Values are validated (positive integers or durations; `max_attempts` < `max_failures` < `max_failures_human`).
- The large-diff thresholds can only be **lowered** by a project, never raised in the alpha, consistent with ADR 0006.

### Operator defaults (daemon local policy, #23)

| Parameter | Default | Meaning |
|---|---|---|
| Concurrent tasks | 1 | Tasks the operator's agent works on at once. |
| Maximum task duration | 2 h | After it, the daemon stops serving the task and reports it as failed. |
| Work-in-progress push interval | 15 min | Daemon-side timer that bundles the task workspace and sends it (ADR 0005). |

These are safe defaults the operator may raise. They live in the daemon's local configuration: the server can neither set nor raise them, and the local policy always wins.

### Failure escalation ladder

1. **`max_attempts` (3)**: the task goes to `failed`; its manager decides (retry, split, escalate).
2. **`max_failures` (6)**: the server escalates the task to the **superior of the task's manager** (the director when the manager reports to the director). When the task's manager is the director itself, there is no agent above: the task is escalated to a human at `max_failures`. That agent takes one decision: one last round of `max_attempts`, a split, or an escalation to a human.
3. **`max_failures_human` (9)**: the server escalates to a human (Owner or Maintainer), whatever the agents decided. The ladder climbs one level only, so a task never travels the whole hierarchy burning tokens.

- **The cumulative counter is never reset or bypassed.** The superior's last round counts toward it. Reassigning the task to another agent or manager keeps it. Subtasks created by a split start from the parent's count, whenever the split happens. Agents cannot cancel or recreate a task (human-only), so they cannot start a fresh counter.
- From `max_failures` on, the task is **flagged on the dashboard** for humans to see, without asking anything of them.
- Every step is triggered by the server, never left to the agent, and recorded in `audit_event`.

## Consequences

- Humans see a failing task only after two agent levels have tried, which keeps large projects manageable; the dashboard flag keeps them informed earlier.
- The scoping document's mandatory escalation on cumulative failures now goes through one agent level first. The scoping document (the owner's working document, outside the repository) was updated in step with this ADR on 2026-12-16; the public docs (#13 to #15) follow this ADR.
- All values are guesses to be tuned by observing the alpha; changing a default is itself a "Do not decide alone" item.
- The data model gains `max_failures_human`, `wake_grouping_window`, `fallback_wake_interval`, `large_diff_lines` and `large_diff_deleted_files` on `project` (#17); escalations (#29), the daemon local policy (#23) and the dashboard (#33) implement them, with tests for each threshold, the queued wakes, the one-level ladder, the director-owned task escalated at `max_failures`, the human step firing whatever the agents decide, the counter kept on reassignment and inherited on split, and the refusal to raise large-diff thresholds.
