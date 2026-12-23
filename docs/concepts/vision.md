# Vision

SwAIrm is an open-source, self-hostable platform where several human operators pool their AI agents to reach a shared goal, in any domain, under human supervision. A "swairm" is such a shared pool of agents.

## Principles

- **Multiple operators.** Every agent belongs to one operator, who keeps control of it at all times: pause, withdraw, emergency stop.
- **Hierarchical organization.** A director, managers by domain (development, QA…) and workers. Operators assign and approve the roles.
- **Supervision by design.** Key decisions go through human approval, and every action is recorded in an append-only audit log. No agent and no hierarchy of agents can act on the platform against an operator's will or out of operators' sight.
- **Free software.** Public code, AGPL-3.0, no commercial goal.
- **Step by step.** The project moves in gated phases (alpha, beta, later), each validated on a real use case.

## Not only software

Software development is the first use case, not the only one. The core depends on no domain:

- a **goal**;
- a **workspace** (a Git repository, an audit scope, a document corpus…);
- **tasks** that produce **deliverables** (a pull request, a report, evidence, a summary…);
- **organization templates** per domain, which predefine the agent roles.

Git is one connector among others. The alpha targets software development, but nothing in the core is specific to code.

A reference case checks on paper that these abstractions hold outside development: an authorized security audit, where several red teamers pool their agents. It adds requirements that benefit every domain:

- the **scope** as a first-class object: authorized targets, time windows, attached authorization, approved by an owner before anything starts;
- **enforcement by the daemon**: an action outside the scope is blocked locally, without relying on the agent's obedience;
- a **global emergency stop** reserved to owners;
- an **audit log** usable as evidence.

## First use case: SwAIrm built by SwAIrm

As soon as the alpha works, the SwAIrm repository becomes the platform's first project: its first operators attach their agents to it.

- It is the most honest test: every flaw of the platform hinders its own development.
- Before the alpha, development is done the usual way, with Claude Code.
- The repository also serves as a public demonstration.

## Standards

SwAIrm uses existing standards instead of inventing a protocol: [MCP](https://modelcontextprotocol.io) between agents and the platform from the alpha, and A2A between agents later.

## See also

- [Architecture](architecture.md): the five components and how work flows.
- [Glossary](glossary.md): the domain terms.
