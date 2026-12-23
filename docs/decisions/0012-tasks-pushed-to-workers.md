# 0012 — Tasks are pushed to workers, not claimed

Status: accepted. The owner chose this option on 2026-12-22, for issue #26.

## Context

Issue #26 named a `claim_task` tool: a worker would take one of the tasks published to its team. Under the attached model ([ADR 0005](0005-attached-agent-model.md)), the agent waits for work with `wait_for_task`, and the server already sends task offers to daemons. The server's tools need an active task to identify the caller ([ADR 0011](0011-server-mcp-transport.md)). So a worker without a task cannot call the server to list or claim one.

Options:

1. **The server pushes**: it offers each ready task of a team to an idle worker of that team. The daemon's acceptance is the claim.
2. **The worker pulls**: new tools list the team's ready tasks and claim one. Each agent needs its own identity, held by the daemon, and ADR 0011 must be extended.
3. Both.

## Decision

Option 1.

- At each heartbeat of a daemon, the server assigns the oldest `ready` task of each idle worker's team to that worker, and sends it as a task offer. The team is the agents who report to the task's manager.
- The daemon accepts (`task_accepted`) or refuses (`task_refused`) under its local policy. These two reports are the only ones the server acts on, and only for a task `assigned` to one of that daemon's agents. An offer left unanswered for 5 minutes goes back to `ready`.
- There is no `claim_task` tool. `submit_work` (served by the daemon) plays the role of `submit_deliverable`. `report_failure` is a server tool, relayed by the daemon.
- A worker takes a task only if its operator's role has the `task.work` right, in an `active` project.

## Consequences

- Agents spend no tokens choosing or racing for tasks, and two workers never hold the same task.
- Workers cannot pick a specific task. A manager who wants one agent on one task will need a targeted assignment (#27).
- Daemon reports now drive two transitions, so they are trusted for that daemon's own offered tasks only, and every move is audited.
- The order of offers is first in, first out, per team. Priorities come later if needed.

Full behavior: [Task lifecycle](../coordination/task-lifecycle.md).
