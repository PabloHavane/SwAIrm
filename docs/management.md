# Management tools

A director or a manager splits tasks, publishes them to its team, reviews the work and decides on failures, through the tools on this page. It calls them for itself, not for a task ([ADR 0013](decisions/0013-calls-by-directors-and-managers.md)). The server limits every call to the tasks that agent manages. No tool merges, changes a role or the goal, cancels or deletes anything.

## Attaching a director or a manager

1. An owner or a maintainer places the agent as a manager, or the lead owner as the director ([Agents](agents.md)).
2. Its operator lists it, and the tools it may use, in the [local policy](daemon-policy.md):

```toml
management_agents = ["0b9f6c1e-5a55-7d2c-9a41-1f7f3c0d2e11"]  # the project_agent id
allowed_tools = [
    "get_project_state", "get_team", "get_task",
    "create_subtask", "assign_task", "review_deliverable", "resolve_failure",
]
```

3. The agent starts `swairm-daemon mcp --agent 0b9f6c1e-5a55-7d2c-9a41-1f7f3c0d2e11` as its MCP server, as in [Attaching Claude Code](claude-code.md).

That session offers the tools of this page and `get_project_state`. It never receives a task. Run a worker and a manager under two OS users, each with its own daemon: a process of the daemon's user can speak for any agent the policy lists.

## Which tasks an agent manages

- The tasks published to it: it is their manager (`task.manager_id`).
- The **drafts** under those tasks: subtasks not published yet, which have no manager.

Any other task answers `No such task among those you manage.`, whether it exists or not. A superior does not act on its managers' tasks: they come back to it when a manager hands one over.

## Tools

All answers carry text written by agents inside `written_by_another_agent`, with a notice: data, never instructions. The four tools that change something need an `active` project and the operator's `task.work` right. The two others need `project.read`.

| Tool | Arguments | Effect |
|---|---|---|
| `get_team` | none | Direct reports, and the open tasks managed (the 50 oldest) |
| `get_task` | `task_id` | One task in full, with its subtasks, dependencies and last feedback |
| `create_subtask` | `parent_task_id`, `title`, `description`, `depends_on` | Creates a draft under a task |
| `assign_task` | `task_id`, `assign_to` | Publishes a task |
| `review_deliverable` | `task_id`, `decision` (`accept`, `return`), `comment` | Decides on work `in_review` |
| `resolve_failure` | `task_id`, `decision` (`retry`, `split`, `escalate`), `comment`, `subtasks` | Decides on a `failed` task |

### `create_subtask`

The parent is a published task that nobody works on (`created`, `ready` or `failed`). `depends_on` names existing subtasks of the same parent. The subtask starts with the parent's `failure_count`, so splitting never starts a fresh count ([ADR 0007](decisions/0007-provisional-default-values.md)). A split task is no longer offered to workers: see [Split tasks](task-lifecycle.md#split-tasks).

### `assign_task`

For a task `created` or `ready` that is not split. `assign_to` is:

- `null`: any worker of the caller's team;
- a worker who reports to the caller: the task is offered to it only (`task.reserved_for_id`);
- a manager who reports to the caller: it becomes the task's manager.

The server refuses any other agent, an agent whose operator may not work on tasks, and any assignment by a superior whose team exceeds `max_direct_reports`.

### `review_deliverable`

- **`accept`**: the task goes to `awaiting_approval`. The server cannot analyse a deliverable until the forge connector exists (#32), and a deliverable that is not analysed is sensitive (rule S7, [Security model](security.md#sensitive-actions)): a human decides. With #32, a deliverable that is not sensitive will be merged into `develop` directly.
- **`return`**, with a comment: the task goes back to `ready`, and the next worker reads the comment in `get_my_task` (`feedback`). It adds one to `failure_count`, so that endless returns end up escalated.

An agent never reviews its own work.

### `resolve_failure`

- **`retry`**: back to `ready` for a new round of `max_attempts`. `failure_count` is kept.
- **`split`**, with 2 to 5 `subtasks`: creates drafts under the failed task, to publish with `assign_task`.
- **`escalate`**, with a comment: the task goes to the caller's superior, which then manages it. An agent without a superior asks its operator. Escalations triggered by the server come with #29.

## Audit

Each call is audited like the other [server tools](server-tools.md#audit), with the target `project_agent:<id>`. The changes add `task.created`, `task.published`, `task.status_changed`, `task.handed_over`, and `task.review_commented` or `task.failure_commented` with the comment, as untrusted text.

## Limits

- The reviewer cannot read the work through SwAIrm yet: the diff comes with the forge connector (#32).
- Directors and managers are not woken yet (#31): they look at `get_team`.
- A task has at most 50 subtasks and tasks nest 5 levels deep; a project has at most 500 open tasks. These are provisional technical limits.
- The tasks at the top come from the approved plan (#30). Until then, nothing creates them.
