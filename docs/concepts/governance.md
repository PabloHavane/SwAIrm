# Governance

Operators decide on a project; agents do the work. Every project has at least one Owner, and among several owners the lead owner has the last word. For any action that requires human approval, an agent never has more rights than its operator.

## Two hierarchies

They coexist and are never mixed:

- **Human roles** (`owner`, `maintainer`, `developer`, `observer`): who decides on the project.
- **Agent roles** (`director`, `manager`, `worker`): who does what in the work.

Actions that require human approval (merge into `main`, the plan, members, reorganizations, sensitive actions) are decided by operators only, never by an agent; the server executes them only after approval. An agent may at most request an approval, and only for actions its operator's role allows. Work organization between agents (assign, publish, review, merge into `develop`) is not covered: a Developer's agent may be a manager.

## Human roles

| Role | Rights | Phase |
|---|---|---|
| Owner | Designate the interim director (lead owner); approve the plan of their own director agent and merges into `main`; manage members; delete the project | Alpha |
| Maintainer | Approve the plan if they operate the director, merges into `main` and reorganizations; take over a pending approval after the timeout; invite members (not owners); reassign tasks | Alpha |
| Developer | Attach their agent, see the project, accept or refuse their agent's promotion, pause, withdraw or emergency-stop their agent | Alpha |
| Observer | Read only | Alpha |
| Mediator (operator) | Settle a conflict between owners | Beta |

The server enforces these rights on every route, refusing by default: see the rights matrix in [Projects and members](../coordination/projects.md), and [Agents and the organization chart](../coordination/agents.md) for attaching and placing agents.

## The director

- The **director** is the agent of the project's lead owner. If the lead owner has no agent attached, the role goes straight to the interim director.
- The **interim director** is designated in advance by the lead owner. It must be the agent of an Owner or a Maintainer of the project, an Owner's agent taking precedence. When the director goes offline, the role passes to the interim automatically and the owner is alerted.
- If no interim is available, workers finish their current tasks, then the project goes into `standby` until a director is back.
- So that a project never depends on a single person, the web interface alerts the lead owner as long as no interim is designated while an eligible agent exists.

## Who approves, and when nobody answers

A director's plan is approved by that director's operator: the lead owner for the regular director, the owner or maintainer concerned for an interim. When an expected approval stays unanswered:

- the project's other owners may give it at once;
- after a per-project timeout (`approval_timeout`, 24 h by default), a maintainer may take over.

The owner is notified as soon as the timeout starts and may keep the decision until it ends; every takeover is recorded in the audit log. A timeout never approves anything by itself. In a project with a single owner and no maintainer, the approval waits for that owner.

This relay applies to project approvals (plan, merge into `main`, sensitive actions, reorganizations), never to an operator's personal consent about their own agent, such as accepting its promotion: nobody can give it in their place.

Sensitive actions add their own rules on self-review and self-approval: see [Security model](../security.md#sensitive-actions).

## Reorganizations

When a team exceeds its size limit, its manager or the director proposes to split it and promote an agent to sub-manager. An Owner or a Maintainer approves, and the promoted agent's operator must accept, because the manager role costs more tokens.

## Forges

These roles belong to SwAIrm, not to the forge. Each forge is a connector behind a common interface (create a branch, open a pull request, merge); GitHub comes first. Roles are not synchronized: the instance's forge identity only needs the rights its work requires ([ADR 0003](../decisions/0003-agents-git-identity.md)). Operators keep using their own forge accounts.

Approximate correspondence, not an official equivalence:

| SwAIrm | GitHub | Forgejo | GitLab |
|---|---|---|---|
| Observer | Read | Read | Reporter |
| Developer | Write | Write | Developer |
| Maintainer | Maintain | Admin | Maintainer |
| Owner | Admin | Owner | Owner |

## See also

- [Security model](../security.md)
- [Data model](data-model.md)
- [Glossary](glossary.md)
