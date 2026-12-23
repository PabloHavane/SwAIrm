# Data model

The server stores the project's shared state in PostgreSQL: who takes part, which agents, which tasks, who approved what. This page gives the alpha model as a conceptual data model (MCD) and a logical data model (MLD), following the Merise method. The schema is built by the Alembic migrations in `migrations/` and declared in `server/src/swairm_server/db/models.py`; storage choices are in [ADR 0009](../decisions/0009-data-access-and-schema-conventions.md). Names are in English; the names of operators and agents are copied into the tables (`operator_name`, `assignee_name`…) so rows are readable without joins.

## Tables

| Table | Purpose | Phase |
|---|---|---|
| `operator` | A registered operator (a human user) | Alpha |
| `operator_session` | A signed-in session of an operator | Alpha |
| `daemon` | An operator's connected machine | Alpha |
| `agent` | An agent attached by an operator | Alpha |
| `project` | A shared goal and its settings | Alpha |
| `membership` | An operator's role in a project | Alpha |
| `project_agent` | An agent's role in a project | Alpha |
| `task` | A unit of work | Alpha |
| `task_dependency` | Order between tasks | Alpha |
| `message` | Messages between agents, the logbook included | Alpha |
| `approval` | A request for human approval | Alpha |
| `wake_request` | A subordinate's request to wake its superior, counted against the wake quota and queued beyond it | Alpha |
| `forge_repository` | The forge repository connected to a project | Alpha |
| `delivery` | The last work received for a task, on its way to the forge | Alpha |
| `audit_event` | The append-only audit log | Alpha |
| `scope_rule` | Authorized scope (targets, time windows, attached authorization) | Beta |

## Conceptual data model (MCD)

Entities (rectangles) carry only their own attributes, identifier underlined; associations (ovals) link them, with their own attributes when they have any. Each line carries the Merise cardinality (minimum, maximum) on the entity's side: how many times one occurrence of the entity takes part in the association. Foreign keys and copied names do not appear here: they arise from the associations in the logical model.

```mermaid
flowchart LR
    OPERATOR["<b>OPERATOR</b><br/><u>id</u><br/>display_name<br/>email<br/>password_hash<br/>created_at"]
    OPERATOR_SESSION["<b>OPERATOR_SESSION</b><br/><u>id</u><br/>token_hash<br/>created_at<br/>last_seen_at<br/>expires_at<br/>revoked_at"]
    DAEMON["<b>DAEMON</b><br/><u>id</u><br/>name<br/>token_hash<br/>created_at<br/>last_seen_at<br/>revoked_at<br/>reported<br/>hold<br/>max_concurrent_tasks<br/>max_task_minutes"]
    AGENT["<b>AGENT</b><br/><u>id</u><br/>name<br/>runtime<br/>status<br/>created_at"]
    PROJECT["<b>PROJECT</b><br/><u>id</u><br/>name<br/>objective<br/>workspace_type<br/>workspace_ref<br/>status<br/>project settings<br/>created_at"]
    PROJECT_AGENT["<b>PROJECT_AGENT</b><br/><u>id</u><br/>agent_role<br/>domain<br/>manager_consent_at<br/>created_at"]
    TASK["<b>TASK</b><br/><u>id</u><br/>title<br/>description<br/>status<br/>attempt_count<br/>failure_count<br/>requires_human_approval<br/>deliverable_ref<br/>feedback<br/>escalation<br/>escalated_from_id<br/>created_at<br/>updated_at<br/>completed_at"]
    MESSAGE["<b>MESSAGE</b><br/><u>id</u><br/>channel<br/>content<br/>created_at"]
    APPROVAL["<b>APPROVAL</b><br/><u>id</u><br/>kind<br/>requested_at<br/>commit_sha<br/>matched_rules<br/>analysis<br/>payload<br/>justification<br/>decision<br/>comment<br/>decided_at"]
    FORGE_REPOSITORY["<b>FORGE_REPOSITORY</b><br/><u>project_id</u><br/>forge<br/>repository<br/>merge_method<br/>requires_checks<br/>created_at"]
    DELIVERY["<b>DELIVERY</b><br/><u>task_id</u><br/>commit_sha<br/>final<br/>status<br/>matched_rules<br/>analysis<br/>patch<br/>branch, pull request and retry state<br/>updated_at"]
    WAKE_REQUEST["<b>WAKE_REQUEST</b><br/><u>id</u><br/>reason<br/>requested_at<br/>delivered_at"]
    AUDIT_EVENT["<b>AUDIT_EVENT</b><br/><u>id</u><br/>actor_type<br/>actor_id<br/>action<br/>target<br/>details<br/>created_at<br/>previous_hash<br/>hash"]

    signs_in([signs in])
    runs([runs])
    owns([owns])
    serves([serves])
    member_of(["member of<br/>role, created_at"])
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
    addressed([is addressed])
    asks_wake([asks to wake])
    woken([is woken by])
    has([has])
    requests([requests])
    concerns([concerns])
    decides([decides])
    records([records])

    OPERATOR ---|"0,n"| signs_in ---|"1,1"| OPERATOR_SESSION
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
    PROJECT ---|"0,1"| connected_to ---|"1,1"| FORGE_REPOSITORY
    TASK ---|"0,1"| delivered_by ---|"1,1"| DELIVERY
    PROJECT_AGENT ---|"0,n"| accepts ---|"0,1"| DELIVERY
    TASK ---|"0,1 subtask"| parent_of ---|"0,n parent"| TASK
    TASK ---|"0,n"| depends_on ---|"0,n"| TASK
    PROJECT_AGENT ---|"0,n"| manages ---|"0,1"| TASK
    PROJECT_AGENT ---|"0,n"| assigned ---|"0,1"| TASK
    PROJECT ---|"0,n"| carries ---|"1,1"| MESSAGE
    PROJECT_AGENT ---|"0,n"| sends ---|"1,1"| MESSAGE
    PROJECT_AGENT ---|"0,n"| addressed ---|"0,1"| MESSAGE
    PROJECT_AGENT ---|"0,n"| asks_wake ---|"1,1"| WAKE_REQUEST
    PROJECT_AGENT ---|"0,n"| woken ---|"1,1"| WAKE_REQUEST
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
| signs in | OPERATOR (0,n) | OPERATOR_SESSION (1,1) | |
| runs | OPERATOR (0,n) | DAEMON (1,1) | |
| owns | OPERATOR (0,n) | AGENT (1,1) | |
| serves | DAEMON (0,n) | AGENT (1,1) | |
| member of | OPERATOR (0,n) | PROJECT (1,n) | role, created_at |
| leads | OPERATOR (0,n) | PROJECT (1,1) | |
| takes part as | AGENT (0,n) | PROJECT_AGENT (1,1) | |
| involves | PROJECT (0,n) | PROJECT_AGENT (1,1) | |
| reports to | PROJECT_AGENT as subordinate (0,1) | PROJECT_AGENT as superior (0,n) | |
| is interim director of | PROJECT_AGENT (0,1) | PROJECT (0,1) | |
| contains | PROJECT (0,n) | TASK (1,1) | |
| is connected to | PROJECT (0,1) | FORGE_REPOSITORY (1,1) | |
| is delivered by | TASK (0,1) | DELIVERY (1,1) | |
| accepts | PROJECT_AGENT (0,n) | DELIVERY (0,1) | accepted_at |
| parent of | TASK as subtask (0,1) | TASK as parent (0,n) | |
| depends on | TASK (0,n) | TASK (0,n) | |
| manages | PROJECT_AGENT (0,n) | TASK (0,1) | |
| is assigned | PROJECT_AGENT (0,n) | TASK (0,1) | |
| carries | PROJECT (0,n) | MESSAGE (1,1) | |
| sends | PROJECT_AGENT (0,n) | MESSAGE (1,1) | |
| is addressed | PROJECT_AGENT (0,n) | MESSAGE (0,1) | |
| asks to wake | PROJECT_AGENT (0,n) | WAKE_REQUEST (1,1) | |
| is woken by | PROJECT_AGENT (0,n) | WAKE_REQUEST (1,1) | |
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

- operator (**id**, display_name, email, password_hash, created_at)
- operator_session (**id**, #operator_id, operator_name, token_hash, created_at, last_seen_at, expires_at, revoked_at)
- daemon (**id**, #operator_id, operator_name, name, token_hash, created_at, last_seen_at, revoked_at, reported, hold, max_concurrent_tasks, max_task_minutes)
- agent (**id**, #operator_id, operator_name, #daemon_id, name, runtime, status, created_at)
- project (**id**, name, objective, workspace_type, workspace_ref, status, max_direct_reports, max_depth, max_attempts, max_failures, max_failures_human, wake_quota, wake_grouping_window, fallback_wake_interval, approval_timeout, large_diff_lines, large_diff_deleted_files, sensitive_patterns, #lead_owner_id, lead_owner_name, #interim_id, direction, created_at)
- membership (**#project_id, #operator_id**, operator_name, role, created_at)
- project_agent (**id**, #project_id, #agent_id, agent_name, agent_role, domain, #reports_to_id, manager_consent_at, created_at)
- task (**id**, #project_id, #parent_task_id, #manager_id, #assignee_id, assignee_name, #reserved_for_id, title, description, status, attempt_count, failure_count, requires_human_approval, deliverable_ref, feedback, escalation, #escalated_from_id, created_at, updated_at, completed_at)
- task_dependency (#project_id, **#task_id, #depends_on_task_id**)
- message (**id**, #project_id, channel, #sender_id, sender_name, #recipient_id, recipient_name, #team_id, content, created_at)
- approval (**id**, #project_id, #requested_by_id, requested_by_name, requested_at, #task_id, kind, commit_sha, matched_rules, analysis, payload, justification, #decided_by_operator_id, decided_by_name, decision, comment, decided_at)
- wake_request (**id**, #project_id, kind, #from_agent_id, from_agent_name, #about_agent_id, #to_agent_id, to_agent_name, reason, requested_at, delivered_at)
- forge_repository (**#project_id**, forge, repository, merge_method, requires_checks, created_at)
- delivery (**#task_id**, #project_id, commit_sha, final, status, matched_rules, analysis, patch, branch_round, pushed_sha, pushed_at, pull_number, #accepted_by_id, accepted_at, detail, error_count, next_try_at, updated_at)
- audit_event (**id**, #project_id, actor_type, actor_id, actor_name, action, target, details, created_at, previous_hash, hash)

### From MCD to MLD

- A (1,1) association becomes a foreign key on the (1,1) side, for example `task.project_id` for "contains".
- A (0,1) association becomes a nullable foreign key: `task.parent_task_id`, `task.manager_id`, `task.assignee_id`, `message.recipient_id`, `message.team_id`, `approval.task_id`, `approval.decided_by_operator_id`, `project.interim_id`, `audit_event.project_id`.
- `task.manager_id`, `task.assignee_id`, `task.reserved_for_id`, `task.escalated_from_id`, `message.sender_id`, `message.recipient_id`, `message.team_id`, `approval.requested_by_id`, `wake_request.from_agent_id`, `wake_request.about_agent_id`, `wake_request.to_agent_id` and `project.interim_id` reference `project_agent`, so a sender or requester always takes part in the project with a known role; `project.lead_owner_id` references `operator`.
- These references, and `task.parent_task_id`, `task_dependency.task_id`, `task_dependency.depends_on_task_id`, `approval.task_id` and `project_agent.reports_to_id`, are composite foreign keys that include `project_id`: the database refuses a reference to another project's agent or task. Likewise `agent` references `daemon` by `(daemon_id, operator_id)`, so an agent always runs on its own operator's daemon.
- `project (id, lead_owner_id)` references `membership`: the lead owner is a member. The check is deferred to the end of the transaction, so a project and its creator's membership are inserted together.
- A (n,n) association becomes a table whose primary key combines both keys: `membership` (with its `role`) and `task_dependency`.
- `project_agent.reports_to_id` (reflexive "reports to") references another `project_agent` row: the hierarchy between agents is specific to each project.
- `audit_event.actor_id` is not a foreign key: the actor may be an operator, an agent or the system, hence `actor_type`; it is empty for the system only.
- `audit_event.id` is a sequence rather than a UUID, so that the hash chain has a strict order and a missing row leaves a gap. Every other table uses UUIDv7 keys (ADR 0009).
- The director's logbook has no table of its own: it is the `message` rows of the `logbook` channel, written by the director and readable by every agent of the project.

## Project settings

All configurable per project by Owners and Maintainers ([ADR 0007](../decisions/0007-provisional-default-values.md)). The database applies the defaults and refuses invalid values:

| Column | Type | Default | Database check |
|---|---|---|---|
| `max_direct_reports` | integer | 5 | > 0 |
| `max_depth` | integer | 3 | > 0 |
| `max_attempts` | integer | 3 | 0 < `max_attempts` < `max_failures` < `max_failures_human` |
| `max_failures` | integer | 6 | (same) |
| `max_failures_human` | integer | 9 | (same) |
| `wake_quota` | integer, per hour per agent | 6 | > 0 |
| `wake_grouping_window` | interval | 2 minutes | > 0 |
| `fallback_wake_interval` | interval | 30 minutes | > 0 |
| `approval_timeout` | interval | 24 hours | > 0 |
| `large_diff_lines` | integer | 1,000 | between 1 and 1,000: lowered, never raised |
| `large_diff_deleted_files` | integer | 20 | between 1 and 20: lowered, never raised |
| `sensitive_patterns` | text array | empty | none: the server checks the [patterns](../hosting/forge.md#project-patterns) |

## Values

Enumerated columns are text with a `CHECK` constraint listing these values (ADR 0009).

| Column | Values |
|---|---|
| `membership.role` | `owner`, `maintainer`, `developer`, `observer` |
| `project_agent.agent_role` | `director`, `manager`, `worker` |
| `agent.status` | `online`, `offline`, `paused`, `stopped` |
| `project.status` | `active`, `standby`, `archived` |
| `project.direction` | `director`, `interim`, `none` |
| `project.workspace_type` | `git` |
| `task.status` | `created`, `ready`, `assigned`, `in_progress`, `in_review`, `awaiting_approval`, `merging`, `done`, `failed`, `cancelled` |
| `task.escalation` | `none`, `superior`, `human` |
| `wake_request.kind` | `progress`, `escalation`, `event` |
| `message.channel` | `logbook`, `team`, `direct` |
| `approval.kind` | `plan`, `reorganization`, `merge_main`, `sensitive_action` |
| `approval.decision` | `pending`, `approved`, `rejected`, `cancelled` |
| `approval.matched_rules` | `S1`, `S2`, `S3`, `S4`, `S5`, `S6`, `S7`, `S8`, `S9`, `large_diff`, `flag` |
| `forge_repository.forge` | `github` |
| `forge_repository.merge_method` | `merge`, `squash`, `rebase` |
| `delivery.status` | `received`, `sending`, `checked`, `merging`, `merged`, `refused` |
| `audit_event.actor_type` | `operator`, `agent`, `system` |

Decisions and escalations are steps, not task statuses.

- `agent.status`: `stopped` is the operator's emergency stop; `paused` is a pause set by the operator.
- `message.channel`: `logbook` is the director's journal; `team` is one channel per manager or director, named by `team_id`, which only this channel has; `direct` reaches one agent, named by `recipient_id`, which only this channel has. Who may write to which channel is enforced by the server ([Messaging](../coordination/messaging.md)).
- `approval.matched_rules`: the sensitive-action rules matched by the server's analysis ([Security model](../security.md#default-rules)), `large_diff` for the thresholds above, `flag` for a reviewer's or an operator's flag.

## Rules on columns

- `task.attempt_count` counts consecutive failures (compared with `max_attempts`); `task.failure_count` counts cumulative failures over the task's life and is never reset (compared with `max_failures` and `max_failures_human`). Both are never negative.
- `task.updated_at` changes on every update; `task.completed_at` is set when the task reaches `done`, `failed` or `cancelled`.
- `approval.commit_sha` is the commit the decision applies to: required for `merge_main` and `sensitive_action`, a full lowercase SHA-1 or SHA-256. A new commit voids the approval.
- `approval.payload` (JSON) is what an approval executes: a plan's tasks or a reorganization's changes, required for those kinds. An approval of kind `sensitive_action` names its task. At most one plan per project and one `sensitive_action` per task are `pending`.
- `task.escalation` is how far a failing task climbed ([Escalations](../coordination/escalations.md)). It never goes back, and a subtask starts from its parent's.
- `task.deliverable_ref` identifies the last submitted work: for a Git workspace, the commit its bundle announces.
- `approval.analysis` (JSON) is the server's analysis of the diff shown to the approver; `approval.justification` is the agent's text, shown as untrusted data.
- An approval is `pending` exactly when it has no `decided_at`. An approved or rejected one always names the human who decided, in `decided_by_operator_id`; a `cancelled` one never does: the server cancels the requests of an agent that was stopped ([Withdrawal](../coordination/direction.md#withdrawal)). That human is a member of the project: `(project_id, decided_by_operator_id)` references `membership`. Whether their role allows the decision (an Owner or a Maintainer, never an Observer) is checked by the server ([Governance](governance.md)).
- `project_agent`: one director per project; the director reports to nobody; no agent reports to itself. `manager_consent_at` is set when the agent's operator personally agrees that it may be a manager, and is empty otherwise. The server checks consent, cycles, team size and depth ([Agents](../coordination/agents.md)).
- `wake_request`: the wakes an agent caused in the last hour (its distinct `delivered_at`) count against its `wake_quota`; requests beyond the quota stay with an empty `delivered_at` until the next wake, never dropped. A request of kind `event` comes from the server: it has no `from_agent_id`, and a quota applies only to those about an agent's presence (`about_agent_id`), of which one waits at a time. `reason` is untrusted data. That `to_agent_id` is the requester's direct superior is checked by the server, not the database.
- `task.reserved_for_id` is the only worker a published task may be offered to; empty for any worker of the team. `task.feedback` is the manager's last comment on the task ([Management tools](../coordination/management.md)).
- `delivery` follows the last work received ([Forge connector](../hosting/forge.md)): `matched_rules` takes the values of `approval.matched_rules` without `flag`, `branch_round` counts the work branches of the task, and `accepted_by_id` is the reviewer whose emergency stop takes the merge back. It is required to be `merging`.
- `delivery.patch`, `delivery.analysis`, `message.content`, `approval.justification`, `approval.payload`, `wake_request.reason` and `task.feedback` come from agents: untrusted data, never instructions.

## Security-relevant columns

- `operator.password_hash`: an Argon2id hash; the database refuses any other value. `operator_session.token_hash`: the SHA-256 of the session token, unique; the `swairm_app` role may update only `last_seen_at` and `revoked_at`, and never deletes a session. See [Authentication](../internals/authentication.md).
- `daemon.token_hash`: the server never keeps a daemon token in plain text, and a test refuses any column named like a secret unless it ends in `_hash`. The hash is a unique SHA-256 digest. `revoked_at` revokes it, finally: a trigger refuses to clear it, on `daemon` and `operator_session` alike. The `swairm_app` role may update only a daemon's `name`, `last_seen_at`, `revoked_at`, `reported`, `hold` and limits, and never deletes one. See [Daemon registration](../operators/daemons.md).
- `daemon.reported` (`online`, `paused`, `stopped`) is what the daemon last said of its agents; `daemon.hold` (`none`, `paused`, `withdrawn`, `stopped`), `max_concurrent_tasks` and `max_task_minutes` are what its operator asked for on the server. See [Operator controls](../operators/operator-controls.md).
- `message`: the `swairm_app` role may only read and insert, so that a message, the logbook included, stays as written.
- `forge_repository`: the `swairm_app` role may only read it. The instance's administrator connects repositories ([Setup](../hosting/forge.md#setup)).
- `audit_event.previous_hash` and `audit_event.hash`: each row holds the SHA-256 of the previous one and its own; the chain cannot fork and has one first entry. Triggers refuse updates, deletes and truncation, and the `swairm_app` role may only read and insert. See [Audit log](../internals/audit-log.md).
- `task.requires_human_approval` is set by the server's detection, a reviewer or an operator, and can only be raised by an agent, never lowered ([ADR 0006](../decisions/0006-sensitive-actions.md)).
- Composite foreign keys keep every reference inside one project (see above): a defense in depth behind the server's own checks.

## See also

- [Governance](governance.md): who may do what.
- [Security model](../security.md)
- [Glossary](glossary.md)
