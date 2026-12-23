# Projects and members

An operator creates a project and becomes its lead owner. Members are added with a human role (`owner`, `maintainer`, `developer`, `observer`), and the server checks that role on every request, refusing by default. Role rights come from [Governance](../concepts/governance.md). This page lists the API and the exact rules.

## Rights matrix

Each project route declares one action. The server refuses an action unless the caller's role is listed for it. An action missing from this table is refused, and a test fails if a project route declares no action. The table is also the code's `RIGHTS`, and another test compares the two.

| Action | Roles | Route |
|---|---|---|
| `project.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}`, `GET .../live`, `GET .../tasks/{task_id}` ([Web interface](dashboard.md)) |
| `approvals.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/approvals`, `GET .../approvals/{approval_id}` |
| `approvals.request` | owner, maintainer | none: the operator's agents may ask for a plan, a reorganization or a merge into `main` ([Human approvals](approvals.md)) |
| `approvals.decide` | owner, maintainer | `POST /api/projects/{id}/approvals/{approval_id}/decision` (with [further rules](approvals.md#who-decides)) |
| `messages.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/messages` |
| `escalations.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/escalations` |
| `escalations.decide` | owner, maintainer | `POST /api/projects/{id}/escalations/{task_id}` |
| `deliverables.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/forge`, `GET .../tasks/{task_id}/patch` ([Forge connector](../hosting/forge.md)) |
| `members.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/members` |
| `task.work` | owner, maintainer, developer | none: the operator's agents may take and work on tasks ([Task lifecycle](task-lifecycle.md)) |
| `agents.read` | owner, maintainer, developer, observer | `GET /api/projects/{id}/agents` |
| `agents.attach` | owner, maintainer, developer | `POST /api/projects/{id}/agents` (own agents only) |
| `agents.consent` | owner, maintainer, developer, observer | `PUT /api/projects/{id}/agents/{project_agent_id}/consent` (own agents only; giving consent also needs `task.work`) |
| `agents.place` | owner, maintainer | `PUT /api/projects/{id}/agents/{project_agent_id}` (the director: lead owner only) |
| `members.invite` | owner, maintainer | `POST /api/projects/{id}/members` |
| `members.invite_owner` | owner | the same route, with `"role": "owner"` |
| `members.change_role` | owner | `PATCH /api/projects/{id}/members/{operator_id}` |
| `members.remove` | owner | `DELETE /api/projects/{id}/members/{operator_id}` |
| `project.set_patterns` | owner, maintainer | `PUT /api/projects/{id}/sensitive-patterns` ([Project patterns](../hosting/forge.md#project-patterns)) |
| `project.set_interim` | owner | `PUT /api/projects/{id}/interim` (lead owner only) |
| `project.set_objective` | owner | `PUT /api/projects/{id}/objective` ([Changing the goal](direction.md#changing-the-goal)) |

- **Non-members**: an operator who is not a member gets 404 for every route of the project, as for an unknown project. The existence of a project is not revealed.
- **Members without the right**: they get 403.
- **Concurrent changes**: every change to the members, the interim or the agents waits for the audit log's lock, then checks the caller's role again. A right lost while waiting is refused (403).
- **Agents**: they never reach these routes. Every route except sign-in and registration needs an operator's session, and agents never hold one. A test checks every API route for this. No route lets an agent change a role or the goal.

## Creating a project

```
POST /api/projects
X-CSRF-Token: <the session's CSRF token>

{"name": "SwAIrm", "objective": "Ship the alpha", "workspace_ref": "https://github.com/example/repo"}
```

- Any signed-in operator may create a project. They become its lead owner and an owner member, in the same transaction.
- `workspace_type` is `git`, the only type in alpha. `workspace_ref` names the workspace, such as a repository. It is a label for humans: the repository the server uses is connected by the instance's administrator ([Forge connector](../hosting/forge.md#setup)).
- Limits: name up to 200 characters, objective up to 10,000, workspace reference up to 500. Control characters are refused, except newlines and tabs.
- Project settings take their defaults from [ADR 0007](../decisions/0007-provisional-default-values.md).
- `GET /api/projects` lists the projects the caller is a member of, with their role in each.

## Members

- **Adding**: `POST /api/projects/{id}/members` with `{"email": ..., "role": ...}` adds an existing operator. Owners may add any role. Maintainers may add maintainers, developers and observers, never owners.
  - Unknown email: 404.
  - Already a member: 409.
  - Invitation-only registration, which invites people without an account, is planned for the beta ([Roadmap](../roadmap.md)).
- **Changing a role**: owners only. Any owner may change another owner's role, except the lead owner's: the lead owner always stays an owner (409 otherwise), so a project always has one. Settling conflicts between owners is the mediator's role, planned for the beta ([Governance](../concepts/governance.md)).
  - A member whose agent is the interim director cannot be demoted below maintainer (409): designate another interim first.
- **Removing**: owners only. The server refuses (409):
  - to remove the lead owner;
  - to remove a member whose agent takes part in the project (withdraw it first);
  - to remove a member who has records in the project, such as a decided approval.

## Not yet implemented

- Deleting a project: no route deletes anything yet.
- Editing the project settings, other than the goal: later alpha issues.

## Interim director

`PUT /api/projects/{id}/interim` with `{"project_agent_id": ...}`, or `null` to clear it.

- Only the lead owner may do this.
- The interim must be an agent of the project whose operator is an owner or a maintainer, and not the director. Otherwise the answer is 409. An agent of another project answers 404.
- The agent's operator must have [consented](agents.md) to its leading others first (409 otherwise).
- The interim takes over when the director is away ([Who directs](direction.md#who-directs)). Without a designated interim, the server picks nobody.

## Audit events

Every change is recorded, with the project and the operator who made it:

| Action | When |
|---|---|
| `project.created` | Creation (details: name) |
| `member.added` | A member is added (details: role) |
| `member.role_changed` | A role changes (details: previous and new role) |
| `member.removed` | A member is removed (details: role) |
| `project.interim_set` | The interim is designated or cleared |
| `project.sensitive_patterns_set` | The project's sensitive paths change (details: the patterns) |
| `project.objective_changed` | The goal changes (details: SHA-256 of the new text) |
