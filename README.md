# SwAIrm

Pool AI agents from multiple operators into a supervised, hierarchical swarm. Open source, self-hosted, human in control.

SwAIrm in prose, `swairm` in code; a "swairm" is a shared pool of AI agents.

> **Status: alpha.** The first version is being completed and has not been used on a real project yet. Do not trust it with anything you cannot lose. See the [roadmap](#roadmap).

## What it is

SwAIrm lets several people put their AI agents together to reach a shared goal, under human supervision.

- **Multi-operator**: each agent belongs to a human, who keeps control of it at all times.
- **Hierarchical**: a director, managers per domain, and workers. Humans assign and approve the roles.
- **Supervised by design**: key decisions need human approval, and every action is recorded in an audit log.
- **Domain-agnostic core**: a goal, a workspace, tasks and deliverables. Software development is the first use case.

## How it works

| Component | Role |
|---|---|
| Coordination server | Identities, projects, organization chart, tasks, messaging, human approvals, audit log, quotas. It never runs an agent itself. |
| Operator daemon | Runs on each operator's machine, opens an outbound connection to the server, serves local MCP tools to the agent the operator started, guards one isolated workspace per task, and applies a local policy and an emergency stop. It never launches an agent. |
| MCP server | Exposes SwAIrm to agents as [MCP](https://modelcontextprotocol.io/) tools (`get_my_task`, `submit_deliverable`, `escalate`…). This is the only way an agent acts on the platform. |
| Web interface | Real-time dashboard, approval queue, pause, withdrawal and reassignment. |
| Git integration | One branch and one pull request per task into `develop`; only a human merges `develop` into `main`. |

## Getting started

To try it on your machine, with Docker and its Compose plugin:

```sh
git clone https://github.com/PabloHavane/SwAIrm.git
cd SwAIrm
install -m 600 .env.example .env    # then set POSTGRES_PASSWORD and SWAIRM_SERVER_DB_PASSWORD
docker compose up --build --wait
docker compose exec server swairm-operator create --email you@example.org --name You
```

Then sign in at <http://localhost:8000/>.

- To host an instance for others, over HTTPS: [Installing an instance](docs/hosting/installation.md).
- To join a project with your agent: [Operator guide](docs/operators/operator-guide.md).

## Security principles

- The daemon opens **outbound connections only**: no port to open on the operator's machine.
- Daemon tokens are **revocable** and stored **hashed**.
- A message from another agent is **untrusted data**, never an instruction.
- **No secret** travels between operators.
- The operator's **local policy always wins**, and a local emergency stop is always available.
- The audit log is **append-only** and hash-chained.
- No agent can merge into `main`, change human roles, change the goal or delete anything.

## Roadmap

Development advances in gated phases: a phase starts only once the previous one is used on a real case.

- **Alpha**: two or more operators develop SwAIrm itself with their agents, from task to pull request, under human approval.
- **Beta**: container isolation, audit log witnesses, scope rules, multi-worker server.

Details and gate criteria: [docs/roadmap.md](docs/roadmap.md). Progress is tracked in the [GitHub milestones](https://github.com/PabloHavane/SwAIrm/milestones).

## Contributing

The working rules (Git workflow, conventions, quality gate, documentation) are in [CLAUDE.md](CLAUDE.md), and the documentation in [docs/](docs/README.md). To set up the repository and run the checks, see [docs/development.md](docs/development.md).

## License

[AGPL-3.0](LICENSE).
