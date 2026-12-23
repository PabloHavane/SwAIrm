# Escalations and wakes

A task that keeps failing climbs one agent level, then reaches the humans. The server decides that, never an agent ([ADR 0007](../decisions/0007-provisional-default-values.md)). Besides, an agent may ask to wake its direct superior, within a quota.

## The failure ladder

Every failed attempt, every overdue task taken back and every returned deliverable adds one to `task.failure_count`, which nothing resets. After each of them, the server checks the project's thresholds:

| Reached | Effect |
|---|---|
| `max_attempts` consecutive failures (3) | The task is `failed`. Its manager is woken and [decides](management.md#resolve_failure). |
| `max_failures` in all (6) | The task is `failed` and goes to the **superior of its manager**, who is woken. Without a superior (the manager is the director), it goes to the humans. |
| `max_failures_human` in all (9) | The task is `failed` and is held for the humans, whatever the agents decided. |

- `task.escalation` records the step: `none`, `superior`, `human`. It never goes back.
- `task.escalated_from_id` is the place the task came from. An [acting interim](direction.md#who-directs) never receives its own task that way: it goes to the humans.
- A task climbs **one** agent level. A manager's own `escalate` decision counts as that step; escalated again, the task goes to the humans.
- Subtasks start from their parent's `escalation`, and from its `failure_count` or that of a `failed` sibling if it is higher: splitting restarts nothing.

## Tasks held for humans

No agent can retry, split or assign a task that is `failed` with `escalation = human`. An owner or a maintainer decides:

| Route | Effect |
|---|---|
| `GET /api/projects/{id}/escalations` | The tasks waiting for a decision, oldest first (up to 100) |
| `POST /api/projects/{id}/escalations/{task_id}` | `{"decision": "retry", "comment": "..."}` or `"cancel"` |

- `retry` gives the task a new round of `max_attempts`; the `comment` reaches the next worker as `feedback`. If it fails again, or its manager returns the work, it comes back to the humans.
- `cancel` is final. Tasks that depend on a cancelled task stay `created`. When the other subtasks of a split task are done, cancelling the last one finishes the split task: `cancelling_also_finishes` lists these tasks, and the decision must repeat the list in `also_finishes`, or the answer is 409.
- The answer is 409 when the task no longer waits for a decision. The task's manager is woken by the decision.
- `written_by_an_agent` holds the task's text: a user interface must show it as text only.

## Other mandatory escalations

- **Sensitive action**: the server opens the [approval](approvals.md#sensitive-work) itself.
- **Abandoned task**: when a task's worker goes silent, the server takes the task back after its [deadline](task-lifecycle.md), counts a failure and wakes the manager.
- **Goal or scope change**: no tool can make one. Only humans set the goal, and tasks outside existing ones only come from an [approved plan](approvals.md#plan).

## Waking a superior

| Tool | Arguments | For |
|---|---|---|
| `report_progress` | `message` | Something the superior should look at |
| `escalate` | `reason` | A doubt or a blocker the agent cannot settle |

Both reach the **direct superior only**, chosen by the server. The text is stored as untrusted data. The agent keeps its task. An agent without a superior tells its operator.

A wake is subject to two project settings:

- **Quota** (`wake_quota`, 6 an hour): how many wakes an hour may carry an agent's requests. Requests beyond the quota are not dropped: they wait for the next wake, whoever causes it, or for the quota to allow one.
- **Grouping** (`wake_grouping_window`, 2 minutes): a wake happens once the first request that may cause it is that old, and delivers every request waiting for that superior. It counts as one wake for every agent whose requests it carries, even if another caused it.

The server's own events (a task failed or was escalated, a human decided) follow the grouping, not the quota.

## Audit

`task.escalated` (details: step, new manager, failure count), by the server or by the manager that escalated; `escalation.resolved` on behalf of the human, with the decision and the comment; `wake.requested` on behalf of the agent, with its text.

## Limits

- A superior receives them only if its agent waits for events ([Wakes](direction.md#wakes)).
- An agent has at most 20 requests waiting (provisional technical limit); past that, the tool refuses.
