# Roadmap

SwAIrm advances in gated phases: alpha, beta, later. A phase starts only once the previous one has passed its gate on a real case, SwAIrm developed by SwAIrm. There are no fixed dates. The current phase is the oldest open [GitHub milestone](https://github.com/PabloHavane/SwAIrm/milestones); its issues define the order of work and their acceptance criteria.

## Why gates

A phase adds features only when the previous one already serves SwAIrm's own development. This keeps the project from flying too high too soon: every feature is tested by its own users before the next layer is built on it.

## Alpha (current)

**Goal**: two or more operators, each with their own daemon and agent, develop SwAIrm itself on the platform, under human supervision.

- Core domain-agnostic (goal, workspace, tasks, deliverables); software development as the first use case.
- Single server worker, task isolation in a dedicated directory, hash-chained audit log, MCP tools.
- Attached agents: each operator starts their own agent ([ADR 0005](decisions/0005-attached-agent-model.md)).
- GitHub as the first forge connector.

### Gate 1: alpha done

Functional

- At least 2 operators, each with their daemon and agent, work on the SwAIrm repository.
- The director proposes a plan, its operator approves it, and the tasks are created.
- A real SwAIrm feature is delivered end to end by agents: task, pull request, review and merge into `develop` by a manager agent, then the merge of `develop` into `main` approved by an operator.
- Withdrawing an agent mid-task requeues the task without losing committed work.
- An offline director is replaced by its interim.

Security

- No action bypassed a required human approval (checked in the audit log).
- The audit log hash chain verifies without error.
- A revoked daemon token can no longer connect.
- An operator's emergency stop immediately cuts their agent off the platform (all MCP tools, task workspace abandoned).

Practical

- An instance installs with `docker compose up` by following the README.
- A new operator connects their agent by following the docs, without help.

## Beta

Starts only after gate 1. Planned scope:

- Container isolation per task, instead of a dedicated directory, and an isolated environment for attached agents.
- Audit log witnesses: each daemon keeps the head hash regularly published by the server, so a full rewrite by the instance administrator is detected ([Security model](security.md#audit-log-integrity)).
- Scope rules (`scope_rule`): authorized targets, time windows, attached authorization, enforced locally by the daemon.
- A mediator role to settle conflicts between owners.
- Invitation-only registration, with email verification ([ADR 0010](decisions/0010-operator-authentication.md)).
- Several server workers with a shared message bus.
- Clarify agent providers' terms for subscription use.
- Re-evaluate Rust for the daemon only (a single binary is simpler to install), not for the server.

Gate 2 criteria are defined before the beta starts.

## Later

Candidates, not commitments:

- A2A between agents, alongside MCP.
- Token quotas per agent.
- More forge connectors after GitHub.
- Organization templates for domains beyond software.
- A Merkle tree with inclusion proofs for the audit log, if the need is confirmed.
- A launched agent mode, where the daemon starts the agent, for strict isolation ([ADR 0004](decisions/0004-agent-providers-terms.md), [ADR 0005](decisions/0005-attached-agent-model.md)).

## See also

- [Vision](concepts/vision.md)
- [Architecture](concepts/architecture.md)
