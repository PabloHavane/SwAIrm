# Data model

The server stores the project's shared state in PostgreSQL: who takes part, which agents, which tasks, who approved what. This page gives the alpha model as a conceptual data model (MCD) and a logical data model (MLD), following the Merise method. It is a first draft, refined by the data-model issue (#17). Names are in English; the names of operators and agents are copied into the tables (`operator_name`, `assignee_name`…) so rows are readable without joins.

## Tables

| Table | Purpose | Phase |
|---|---|---|
| `operator` | A registered operator (a human user) | Alpha |
| `daemon` | An operator's connected machine | Alpha |
| `agent` | An agent attached by an operator | Alpha |
| `project` | A shared goal and its settings | Alpha |
| `membership` | An operator's role in a project | Alpha |
| `project_agent` | An agent's role in a project | Alpha |
| `task` | A unit of work | Alpha |
| `task_dependency` | Order between tasks | Alpha |
| `message` | Messages between agents, the logbook included | Alpha |
| `approval` | A request for human approval | Alpha |
| `audit_event` | The append-only audit log | Alpha |
| `scope_rule` | Authorized scope (targets, time windows, attached authorization) | Beta |

## Conceptual data model (MCD)

Entities (rectangles) carry only their own attributes, identifier underlined; associations (ovals) link them, with their own attributes when they have any. Each line carries the Merise cardinality (minimum, maximum) on the entity's side: how many times one occurrence of the entity takes part in the association. Foreign keys and copied names do not appear here: they arise from the associations in the logical model.

```mermaid
flowchart LR
    OPERATOR["<b>OPERATOR</b><br/><u>id</u><br/>display_name<br/>email<br/>created_at"]
    DAEMON["<b>DAEMON</b><br/><u>id</u><br/>token_hash<br/>last_seen_at<br/>revoked_at"]
    AGENT["<b>AGENT</b><br/><u>id</u><br/>name<br/>runtime<br/>status"]
    PROJECT["<b>PROJECT</b><br/><u>id</u><br/>name<br/>objective<br/>workspace_type<br/>workspace_ref<br/>status<br/>project settings"]
    PROJECT_AGENT["<b>PROJECT_AGENT</b><br/><u>id</u><br/>agent_role<br/>domain"]
    TASK["<b>TASK</b><br/><u>id</u><br/>title<br/>description<br/>status<br/>attempt_count<br/>requires_human_approval<br/>deliverable_ref"]
    MESSAGE["<b>MESSAGE</b><br/><u>id</u><br/>channel<br/>content<br/>created_at"]
    APPROVAL["<b>APPROVAL</b><br/><u>id</u><br/>kind<br/>decision<br/>comment<br/>decided_at"]
    AUDIT_EVENT["<b>AUDIT_EVENT</b><br/><u>id</u><br/>actor_type<br/>actor_id<br/>action<br/>target<br/>details<br/>created_at<br/>previous_hash"]

    runs([runs])
    owns([owns])
    serves([serves])
    member_of(["member of<br/>role"])
    leads([leads])
    takes_part([takes part as])
    involves([involves])
    reports_to([reports to])
    interim_of([is interim director of])
    contains([contains])
    parent_of([parent of])
    depends_on([depends on])
    manages([manages])
    assigned([is assigned])
    carries([carries])
    sends([sends])
    has([has])
    requests([requests])
    concerns([concerns])
    decides([decides])
    records([records])

    OPERATOR ---|"0,n"| runs ---|"1,1"| DAEMON
    OPERATOR ---|"0,n"| owns ---|"1,1"| AGENT
    DAEMON ---|"0,n"| serves ---|"1,1"| AGENT
    OPERATOR ---|"0,n"| member_of ---|"1,n"| PROJECT
    OPERATOR ---|"0,n"| leads ---|"1,1"| PROJECT
    AGENT ---|"0,n"| takes_part ---|"1,1"| PROJECT_AGENT
    PROJECT ---|"0,n"| involves ---|"1,1"| PROJECT_AGENT
    PROJECT_AGENT ---|"0,1 subordinate"| reports_to ---|"0,n superior"| PROJECT_AGENT
    PROJECT_AGENT ---|"0,1"| interim_of ---|"0,1"| PROJECT
    PROJECT ---|"0,n"| contains ---|"1,1"| TASK
    TASK ---|"0,1 subtask"| parent_of ---|"0,n parent"| TASK
    TASK ---|"0,n"| depends_on ---|"0,n"| TASK
    PROJECT_AGENT ---|"0,n"| manages ---|"0,1"| TASK
    PROJECT_AGENT ---|"0,n"| assigned ---|"0,1"| TASK
    PROJECT ---|"0,n"| carries ---|"1,1"| MESSAGE
    PROJECT_AGENT ---|"0,n"| sends ---|"1,1"| MESSAGE
    PROJECT ---|"0,n"| has ---|"1,1"| APPROVAL
    PROJECT_AGENT ---|"0,n"| requests ---|"1,1"| APPROVAL
    TASK ---|"0,n"| concerns ---|"0,1"| APPROVAL
    OPERATOR ---|"0,n"| decides ---|"0,1"| APPROVAL
    PROJECT ---|"0,n"| records ---|"0,1"| AUDIT_EVENT
```

How to read it: "OPERATOR (0,n) runs (1,1) DAEMON" means an operator runs zero or more daemons, and a daemon is run by exactly one operator.

Associations and their cardinalities:

| Association | Entity A (card.) | Entity B (card.) | Attributes |
|---|---|---|---|
| runs | OPERATOR (0,n) | DAEMON (1,1) | |
| owns | OPERATOR (0,n) | AGENT (1,1) | |
| serves | DAEMON (0,n) | AGENT (1,1) | |
| member of | OPERATOR (0,n) | PROJECT (1,n) | role |
| leads | OPERATOR (0,n) | PROJECT (1,1) | |
| takes part as | AGENT (0,n) | PROJECT_AGENT (1,1) | |
| involves | PROJECT (0,n) | PROJECT_AGENT (1,1) | |
| reports to | PROJECT_AGENT as subordinate (0,1) | PROJECT_AGENT as superior (0,n) | |
| is interim director of | PROJECT_AGENT (0,1) | PROJECT (0,1) | |
| contains | PROJECT (0,n) | TASK (1,1) | |
| parent of | TASK as subtask (0,1) | TASK as parent (0,n) | |
| depends on | TASK (0,n) | TASK (0,n) | |
| manages | PROJECT_AGENT (0,n) | TASK (0,1) | |
| is assigned | PROJECT_AGENT (0,n) | TASK (0,1) | |
| carries | PROJECT (0,n) | MESSAGE (1,1) | |
| sends | PROJECT_AGENT (0,n) | MESSAGE (1,1) | |
| has | PROJECT (0,n) | APPROVAL (1,1) | |
| requests | PROJECT_AGENT (0,n) | APPROVAL (1,1) | |
| concerns | TASK (0,n) | APPROVAL (0,1) | |
| decides | OPERATOR (0,n) | APPROVAL (0,1) | |
| records | PROJECT (0,n) | AUDIT_EVENT (0,1) | |

- An operator owns zero or more agents; each agent belongs to exactly one operator.
- An agent's participation in a project is an entity (PROJECT_AGENT), not a plain association, because it carries the "reports to" hierarchy, which is specific to each project.
- An audit event may concern no project (for example a daemon registration), hence (0,1).
- A project is created together with its creator's `owner` membership; the creator becomes its lead owner. This satisfies both "leads" (1,1) and "member of" (1,n).

## Logical data model (MLD)

Notation: primary key in **bold**, foreign key prefixed with `#`. The `*_name` columns are deliberate copies.

- operator (**id**, display_name, email, created_at)
- daemon (**id**, #operator_id, operator_name, token_hash, last_seen_at, revoked_at)
- agent (**id**, #operator_id, operator_name, #daemon_id, name, runtime, status)
- project (**id**, name, objective, workspace_type, workspace_ref, status, max_direct_reports, max_depth, max_attempts, max_failures, max_failures_human, wake_quota, wake_grouping_window, fallback_wake_interval, approval_timeout, large_diff_lines, large_diff_deleted_files, #lead_owner_id, lead_owner_name, #interim_id)
- membership (**#project_id, #operator_id**, operator_name, role)
- project_agent (**id**, #project_id, #agent_id, agent_name, agent_role, domain, #reports_to_id)
- task (**id**, #project_id, #parent_task_id, #manager_id, #assignee_id, assignee_name, title, description, status, attempt_count, requires_human_approval, deliverable_ref)
- task_dependency (**#task_id, #depends_on_task_id**)
- message (**id**, #project_id, channel, #sender_id, sender_name, content, created_at)
- approval (**id**, #project_id, #requested_by_id, requested_by_name, #task_id, kind, #decided_by_operator_id, decided_by_name, decision, comment, decided_at)
- audit_event (**id**, #project_id, actor_type, actor_id, actor_name, action, target, details, created_at, previous_hash)

### From MCD to MLD

- A (1,1) association becomes a foreign key on the (1,1) side, for example `task.project_id` for "contains".
- A (0,1) association becomes a nullable foreign key: `task.parent_task_id`, `task.manager_id`, `task.assignee_id`, `approval.task_id`, `approval.decided_by_operator_id`, `project.interim_id`, `audit_event.project_id`.
- `task.manager_id`, `task.assignee_id`, `message.sender_id`, `approval.requested_by_id` and `project.interim_id` reference `project_agent`, so a sender or requester always takes part in the project with a known role; `project.lead_owner_id` references `operator`.
- A (n,n) association becomes a table whose primary key combines both keys: `membership` (with its `role`) and `task_dependency`.
- `project_agent.reports_to_id` (reflexive "reports to") references another `project_agent` row: the hierarchy between agents is specific to each project.
- `audit_event.actor_id` is not a foreign key: the actor may be an operator, an agent or the system, hence `actor_type`.
- The director's logbook has no table of its own: it is the `message` rows of the `logbook` channel, written by the director and readable by every agent of the project.

## Project settings

All configurable per project by Owners and Maintainers ([ADR 0007](decisions/0007-provisional-default-values.md)): `max_direct_reports`, `max_depth`, `max_attempts`, `max_failures`, `max_failures_human`, `wake_quota`, `wake_grouping_window`, `fallback_wake_interval`, `approval_timeout`, `large_diff_lines`, `large_diff_deleted_files`.

## Values

| Column | Values |
|---|---|
| `membership.role` | `owner`, `maintainer`, `developer`, `observer` |
| `project_agent.agent_role` | `director`, `manager`, `worker` |
| `project.status` | `active`, `standby`, `archived` |
| `task.status` | `created`, `ready`, `assigned`, `in_progress`, `in_review`, `awaiting_approval`, `done`, `failed`, `cancelled` |
| `approval.kind` | `plan`, `reorganization`, `merge_main`, `sensitive_action` |
| `approval.decision` | `pending`, `approved`, `rejected` |

Decisions and escalations are steps, not task statuses.

## Security-relevant columns

- `daemon.token_hash`: the server never keeps a daemon token in plain text. `revoked_at` revokes it.
- `audit_event.previous_hash`: each row holds the hash of the previous one; the table accepts inserts only. See [Security model](security.md#audit-log-integrity).
- `task.requires_human_approval` is set by the server's detection, a reviewer or an operator, and can only be raised by an agent, never lowered ([ADR 0006](decisions/0006-sensitive-actions.md)).

## See also

- [Governance](governance.md): who may do what.
- [Security model](security.md)
- [Glossary](glossary.md)
