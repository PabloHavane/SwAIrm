# Task lifecycle

A task moves through ten statuses. The server allows only the moves listed below: any other move is refused, and every move is written to the [audit log](../internals/audit-log.md). Tasks reach workers by push ([ADR 0012](../decisions/0012-tasks-pushed-to-workers.md)). The server offers a ready task to an idle worker of the task's team. The worker's daemon accepts or refuses it under its [local policy](../operators/daemon-policy.md). The agent picks the task up with [`wait_for_task`](../internals/agent-tools.md#wait_for_task), hands its work in with `submit_work`, or gives up with `report_failure`.

## Statuses

| Status | Meaning |
|---|---|
| `created` | The task exists, but is not published yet (it has no manager), or one of its dependencies is not `done`. |
| `ready` | Published to its manager's team, every dependency `done`: waiting for a worker. |
| `assigned` | Offered to one worker. Its daemon has not accepted yet. |
| `in_progress` | The worker's daemon accepted it: the workspace exists and the agent works. |
| `in_review` | The worker submitted its final work. The manager [reviews it](management.md#review_deliverable). |
| `awaiting_approval` | The deliverable is sensitive: it waits for a human ([ADR 0006](../decisions/0006-sensitive-actions.md), [Human approvals](approvals.md)). |
| `merging` | Accepted: the [forge connector](../hosting/forge.md) merges it into `develop` once the forge's checks pass. |
| `done` | Accepted, and merged when the project has a connected repository. Terminal. |
| `failed` | The task failed `max_attempts` times in a row ([ADR 0007](../decisions/0007-provisional-default-values.md)). Its manager [decides what comes next](management.md#resolve_failure). |
| `cancelled` | Cancelled by a human. Terminal. |

## Transitions

| From | To | Trigger |
|---|---|---|
| `created` | `ready` | The server, once the task has a manager and every dependency is `done` |
| `created` | `done` | The server: the task is [split](#split-tasks) and its subtasks are done |
| `created` | `cancelled` | A human |
| `ready` | `assigned` | The server, offering the task to an idle worker of its team |
| `ready` | `done` | The server: the task is split and its subtasks are done |
| `ready` | `cancelled` | A human |
| `assigned` | `in_progress` | The worker's daemon accepts the offer (`task_accepted`) |
| `assigned` | `ready` | The daemon refuses it (`task_refused`), or does not answer within 5 minutes |
| `assigned` | `cancelled` | A human |
| `in_progress` | `in_review` | The worker submits its final work (`submit_work`) |
| `in_progress` | `ready` | The worker reports a failure (`report_failure`), or the server's deadline passes, and attempts remain |
| `in_progress` | `failed` | The same, for the `max_attempts`-th failure in a row, or when its failures [climb a step](escalations.md#the-failure-ladder) |
| `in_progress` | `cancelled` | A human |
| `in_review` | `merging` | The manager accepts work that is not sensitive |
| `in_review` | `done` | The work was merged on the forge while its merge was being taken back |
| `in_review` | `awaiting_approval` | The manager accepts the work, which is sensitive or not analysed ([`review_deliverable`](management.md#review_deliverable)) |
| `in_review` | `ready` | The manager returns the work with a comment, or the server [refuses it](../hosting/forge.md#the-path-of-a-deliverable) |
| `in_review` | `failed` | The same, and the task's failures [climb a step](escalations.md#the-failure-ladder) |
| `in_review` | `cancelled` | A human |
| `awaiting_approval` | `merging` | An owner or a maintainer [approves](approvals.md#sensitive-work) |
| `awaiting_approval` | `done` | The same, when the server has nothing to merge: no connected repository, or work [a human applies](../hosting/forge.md#work-a-human-applies) |
| `awaiting_approval` | `ready` | An owner or a maintainer rejects it, with a comment |
| `awaiting_approval` | `failed` | A human rejects the work, and its failures climb a step |
| `awaiting_approval` | `cancelled` | A human |
| `awaiting_approval` | `in_review` | The agent that accepted the work is stopped, which [cancels its request](direction.md#withdrawal) |
| `merging` | `done` | The server merged the work |
| `merging` | `ready` | The merge is impossible: a check failed, a conflict, a pull request changed on the forge, or 24 hours went by |
| `merging` | `failed` | The same, and the task's failures climb a step |
| `merging` | `in_review` | The agent that accepted the work is stopped in an emergency |
| `merging` | `cancelled` | A human |
| `failed` | `ready` | The manager retries it ([`resolve_failure`](management.md#resolve_failure)), or a human once it [reached them](escalations.md#tasks-held-for-humans) |
| `failed` | `done` | The server: the task is split and its subtasks are done |
| `failed` | `cancelled` | A human, once the task reached them |

```mermaid
stateDiagram-v2
    [*] --> created
    created --> ready
    ready --> assigned
    assigned --> in_progress
    assigned --> ready
    in_progress --> in_review
    in_progress --> ready
    in_progress --> failed
    in_review --> merging
    in_review --> done
    in_review --> awaiting_approval
    in_review --> ready
    in_review --> failed
    awaiting_approval --> in_review
    awaiting_approval --> merging
    awaiting_approval --> done
    awaiting_approval --> ready
    awaiting_approval --> failed
    merging --> done
    merging --> ready
    merging --> failed
    merging --> in_review
    failed --> ready
    done --> [*]
    cancelled --> [*]
```

Any status but `done` and `cancelled` may also go to `cancelled`, by a human; the diagram leaves those arrows out. The state machine allows cancelling from anywhere, but the API only cancels a task held for humans. Agents cannot cancel or delete a task.

A task that goes back to `ready` loses its assignee, so the next worker is chosen afresh. Elsewhere the assignee stays, as the author of the work.

## Split tasks

A manager may split a task that nobody works on into subtasks ([Management tools](management.md)). While it has a subtask that is not cancelled, the task itself is not offered to workers. It is `done` as soon as all its subtasks are `done`, cancelled ones aside. If they are all cancelled, it can be offered again. Subtasks wait for their parent's dependencies: none becomes `ready` while the parent is `created`.

## Dependencies and publication

A task is **published** to a team when it has a manager (`task.manager_id`). The team is the agents who report to that manager. A published task in `created` becomes `ready` once every task it depends on (`task_dependency`) is `done`. The server checks this as soon as a task is `done`, and whenever it looks for work for a daemon.

## How a task reaches a worker

At the heartbeat of a daemon ([Heartbeat](../internals/daemon-protocol.md#heartbeat)), and at most once per heartbeat interval on average however often the daemon pings, the server:

1. puts back to `ready` the tasks offered more than 5 minutes ago and never accepted, and takes back the tasks [held for too long](#working-submitting-failing);
2. lists the daemon's **idle workers**: agents with the `worker` role and a superior, in an `active` project, holding no `assigned` or `in_progress` task, and whose operator's role has the `task.work` right ([Projects](projects.md)). An observer's agent never takes a task: **an agent never has more rights than its operator**;
3. moves `created` tasks of those projects to `ready` when they qualify;
4. gives each idle worker the oldest `ready` task **of its own team**, not split and not reserved for another worker, which becomes `assigned`, with that worker as assignee, and sends it as a [task offer](../internals/daemon-protocol.md#task-offers), at most 8 per heartbeat.

The daemon answers with a `task_accepted` or `task_refused` report. A report changes a task only if that task is `assigned` to one of that daemon's agents: it can neither take nor release another daemon's task. A refused task is not offered to the same worker again for 5 minutes.

The offer carries the Git identity the agent commits under. Its name is the agent's name, with any other character than letters, digits, spaces, `.`, `_` and `-` replaced. Its address is `agent-<agent id>@agents.swairm.invalid`, a reserved domain that never receives mail.

## Working, submitting, failing

- **Right to work**: the `task.work` right is checked again on every bundle transfer. If an operator becomes an observer or leaves the project, their agent can no longer download, send or submit work for its task.
- **Submitting**: `submit_work` sends the final bundle ([Bundles](../internals/daemon-protocol.md#bundles)). Once the server keeps it, the task goes to `in_review`. The base bundle and work-in-progress routes then refuse the task, so the worker's daemon stops sending work. One exception: a daemon that sends again exactly the work the server holds (same SHA-256), because the first answer was lost, gets a success. Nothing changes and nothing is audited again.
- **Failing**: `report_failure` (a reason, 1 to 1000 characters) is served by the server ([Server tools](../internals/server-tools.md)). The daemon first sends the committed work as work in progress, then relays the call. The server increments `attempt_count` and `failure_count`. The task goes back to `ready`, or to `failed` once `attempt_count` reaches the project's `max_attempts` (3 by default). Once the server agrees, the daemon closes the task. It deletes the workspace if the work was sent, and otherwise leaves it on disk for the operator. The reason is kept in the audit log (`task.failure_reported`) as untrusted text.
- **Going silent**: the daemon enforces its own [maximum task duration](../operators/daemon-policy.md) (2 hours by default, 24 at most). As a backstop, the server takes back a task that has been `in_progress` for 25 hours, and counts it as a failed attempt. A daemon that accepts work and disappears cannot hold a task forever.
- `attempt_count` is reset when the task is done, and `failure_count` is never reset ([ADR 0007](../decisions/0007-provisional-default-values.md)). At `max_failures`, the task is [escalated](escalations.md).

## Limits

- One task per worker at a time. The daemon's own quota (`max_concurrent_tasks`) may refuse even that one.
- A worker that goes offline without a withdrawal keeps its task until the 25-hour deadline at the latest. A [withdrawn](direction.md#withdrawal) worker's task goes back to `ready` at once.
- The 25-hour deadline, the 5-minute offer timeout, the 5-minute refusal backoff and the 8 offers per heartbeat are provisional technical limits. The backoff is kept in memory (single server worker).
