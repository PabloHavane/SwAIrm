# Human approvals

Some decisions belong to humans: the plan, reorganizations, sensitive work and merges into `main`. An agent may only ask. An owner or a maintainer decides through the API, and the server then does exactly what was shown to them. Without a decision, nothing happens, however long the request waits. The rules come from [Governance](governance.md) and [ADR 0006](decisions/0006-sensitive-actions.md).

## Requests

| Kind | Asked with | By | On approval |
|---|---|---|---|
| `plan` | `propose_plan` | The director | The plan's tasks are created |
| `reorganization` | `propose_reorganization` | The director or a manager | The agents change place |
| `sensitive_action` | `review_deliverable` (accept) or `request_approval` | The task's manager | The task is `done` |
| `merge_main` | `request_approval` | The director | The decision is recorded (the merge comes with #32) |

An agent never asks for more than its operator could decide: a plan, a reorganization or a merge into `main` needs an operator who is an owner or a maintainer (`approvals.request`). The manager agent of a developer asks its superior to propose the change. Holding risky work is open to every reviewer, since it only adds a human check.

These rights are checked again on approval: if the agent is no longer the director or a manager, if its operator lost the role, or if a change is no longer inside its team, the approval answers 409. Reject such a request.

At most one `plan` and one `merge_main` wait per project, one `reorganization` per agent, and one `sensitive_action` per task. The agent reads the decisions and comments in `get_team`.

### Plan

`propose_plan` takes a `summary` and 1 to 20 `tasks`, each with a `key`, a `title`, a `description` and `depends_on`: the keys of tasks **listed earlier** in the plan.

```json
{
  "summary": "Accounts first, then the API.",
  "tasks": [
    {"key": "accounts", "title": "Operator accounts", "description": "..."},
    {"key": "api", "title": "Project API", "description": "...", "depends_on": ["accounts"]}
  ]
}
```

On approval, the server creates these tasks with the director as their manager. The director splits and assigns them ([Management tools](management.md)). A task without dependencies is `ready` at once, and may be offered to workers who report directly to the director. 

### Reorganization

`propose_reorganization` takes a `justification` and 1 to 10 `changes`, applied **in order**: promote an agent before moving others under it.

```json
{
  "justification": "Nine workers for one manager.",
  "changes": [
    {"project_agent_id": "<lead>", "agent_role": "manager", "reports_to": "<me>", "domain": "api"},
    {"project_agent_id": "<worker>", "agent_role": "worker", "reports_to": "<lead>"}
  ]
}
```

- Each change gives the agent's whole new place: role, superior and domain (empty if left out).
- A manager proposes changes inside its own team, at any level. The director proposes for the whole project. Nobody proposes to change the director.
- The answer lists the promoted agents whose operator has not consented yet. **Only that operator can [consent](agents.md#consent)**: the approver cannot do it for them, and the approval answers 409 until they do.
- The rules of [Agents](agents.md) apply again on approval. If one change is refused, none is applied.

### Sensitive work

When a manager accepts work that needs a human, the task goes to `awaiting_approval` and the server opens the request itself. Until the forge connector exists (#32), that is all accepted work: the server cannot analyse it, so rule `S7` applies. A reviewer who judges work risky calls `request_approval` with `kind: "sensitive_action"` and the `task_id`: the request also carries `flag`, and its justification.

- **Approve**: the task is `done`. Nothing is merged before #32.
- **Reject**: the task goes back to `ready` with the comment as `feedback`, and `failure_count` grows by one.

A split task has no review of its own: it is done with its last subtask. When approving would finish such parents, `also_finishes` lists them: check that the subtasks really cover them, or reject. The approval sends that list back, and answers 409 if it changed meanwhile. A subtask of a task marked sensitive is sensitive too.

The decision is about **one commit**, named by the submitted bundle. The task must still wait for it on that commit, or the approval answers 409.

## Who decides

The caller needs `approvals.decide` (owner or maintainer), read again once the server holds the audit log's lock. Then:

| Kind | Who |
|---|---|
| `plan` | The director's operator, or any other owner, at once. A maintainer once `approval_timeout` has passed (24 h by default). |
| `reorganization`, `merge_main` | Any owner or maintainer |
| `sensitive_action` | Any owner or maintainer. To approve work by their **own** agent, only if the project has no other owner or maintainer. They may always reject it. |

The timeout never approves anything: it only lets a maintainer decide. Approving needs an `active` project; rejecting is always possible.

## API

| Route | Effect |
|---|---|
| `GET /api/projects/{id}/approvals?decision=pending` | Up to 100 requests: `pending` (default, oldest first), `approved`, `rejected` or `cancelled` (latest first) |
| `GET /api/projects/{id}/approvals/{approval_id}` | One request in full |
| `POST /api/projects/{id}/approvals/{approval_id}/decision` | Decide |

```json
{"decision": "approve", "commit_sha": "<the commit shown>", "comment": "Optional"}
```

- `decision` is `approve` or `reject`. A rejection needs a `comment`.
- `commit_sha` is required when the request has one, and must match it (409 otherwise): the human confirms what they looked at.
- `also_finishes` repeats the list shown by the request, when it is not empty (409 otherwise).
- `placements` repeats the changes shown by a reorganization (409 if an agent's place changed since).
- A decision is final. A second one answers 409.
- An emergency stop cancels the requests of the stopped agent ([Withdrawal](direction.md#withdrawal)): nothing they describe happens, and the work it had accepted goes back to `in_review`.
- In answers, `you_may_not_approve` says why the caller is not the one to approve now, or is `null`. Approving may still answer 409 for a reason that concerns the request itself, such as a missing consent. `takeover_at` says when a maintainer may decide on a plan.
- For a pending reorganization, `placements` gives each change with the agent's name and operator, its `current` place and its `new` one: role, superior with its id and operator, and domain, as the server knows them. Trust it, not the names in the justification. A change without a domain clears the current one. It is `null` once the request is settled: the audit log says what was done.
- `written_by_an_agent` holds the justification and the exact `payload` that an approval executes. It is untrusted text: read it before approving, and a user interface must show it as text only.

## Audit

`approval.requested`, on behalf of the agent, then `approval.approved` or `approval.rejected`, on behalf of the human, with the kind, the task, the commit, the matched rules, the comment and the `basis` of the decision: `director_operator`, `owner`, `takeover_after_timeout`, `only_approver` or `role`. The changes that follow are audited for the human who approved them (`task.created`, `agent.placed`, `task.status_changed`).

## Limits

- The approver cannot see the diff through SwAIrm yet, and the commit is the one the daemon announced: the server checks the bundle's content with the forge connector (#32).
- Nobody is notified of a request yet: read the list. The approval queue page comes with #34.
- A plan's tasks all belong to the director. Marking some of them sensitive in advance is not possible yet.
