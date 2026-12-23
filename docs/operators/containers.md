# The operator's containers

`agent.sh` runs an operator's side of SwAIrm in three containers, described by `operator/compose.yml` and `operator/Dockerfile`. This page says what each one does, what they protect, and how to adapt them. To start, follow the [operator guide](operator-guide.md).

```mermaid
flowchart LR
    subgraph M["Your machine"]
        D["daemon<br/>token, policy"]
        A["agent<br/>Claude Code"]
        E["egress<br/>allowed domains"]
        A -- "local socket" --> D
        A -- "HTTPS" --> E
    end
    D -- "WebSocket, HTTPS" --> S["SwAIrm instance"]
    E --> C["Claude, and what you allow"]
```

| Container | Holds | Reaches |
|---|---|---|
| `daemon` | The daemon's token, your policy, the daemon's private state, the task workspaces | The network |
| `agent` | Claude Code with its own sign-in, the task workspaces | The daemon's socket, and `egress` |
| `egress` | The list of allowed domains | The network |

You start the agent, with `./agent.sh work`. Neither the daemon nor the server ever does ([ADR 0005](../decisions/0005-attached-agent-model.md)).

## What they protect

- **Your files**: no directory of your machine is mounted. Workspaces, settings and sign-in live in Docker volumes.
- **The daemon's token and policy**: they are not in the agent's container, and the daemon refuses an agent that runs in its own. The agent cannot stop, restart or reconfigure the daemon.
- **Your network**: the agent has no route out. It reaches the allowed domains over HTTPS through `egress`, which refuses private addresses. Your machine has no address on the agent's network, hence Docker Engine 28 or later.
- **The system**: every container runs as an ordinary user, without any capability, on a read-only image.
- **Its own confinement**: Claude Code's settings in the image belong to root. The rules, hooks and MCP servers that an agent would write for itself are not used.

What they do not protect:

- **Your model access**: the agent uses its own sign-in, so it can read it. Whatever makes your agent misbehave can use it up, within your plan's limits.
- **What the allowed domains accept**: the agent can send the code it works on to any domain you allow. The filter sees names, not contents.
- **One task from the next**: the agent's home directory and the other tasks' workspaces stay visible to it. `./agent.sh stop` leaves the workspaces in place, for you to inspect with `./agent.sh shell`.
- **A flaw in Docker or in the kernel**: containers share your machine's kernel. For a stronger wall, run all this in a virtual machine.

Inside its container, Claude Code runs shell commands without asking: the container is the limit, and Claude Code's own sandbox is not used.

## Network and packages

Copy `operator/.env.example` to `operator/.env`, then edit it:

```sh
# Domains the agent may reach over HTTPS, besides Claude's own. A leading dot allows the
# subdomains too; do not list a name and its dotted form together.
SWAIRM_ALLOWED_DOMAINS="pypi.org files.pythonhosted.org"
# Debian packages to install in the agent's container.
SWAIRM_EXTRA_PACKAGES="make nodejs npm"
```

Then run `./agent.sh start`, close the agent and start it again. The image already has Python, uv, Git, ripgrep and curl.

Allow as little as the project needs. A domain where anyone can publish or send data, such as a paste site or a code host, is a way out for the code.

## Settings

`./agent.sh setup` writes the address, the token and a careful [policy](daemon-policy.md): the tools of the agent's role, one task at a time, two hours per task. Run it again to change the role or the token: an empty answer keeps the current token. To read the policy:

```sh
docker compose -p swairm-agent -f operator/compose.yml run --rm --entrypoint cat setup /home/swairm/.config/swairm/policy.toml
```

## Several agents

One set of containers serves one daemon and one role. For a worker and a manager on the same machine, give the second a name, with a daemon of its own on the instance:

```sh
SWAIRM_AGENT=manager ./agent.sh setup
SWAIRM_AGENT=manager ./agent.sh work
```

## Removing everything

`./agent.sh withdraw` first, so that the work leaves. Then the following **deletes** the token, the policy, the workspaces and Claude Code's sign-in. Revoke the token on the page **My agents** too.

```sh
docker compose -p swairm-agent -f operator/compose.yml --profile agent --profile setup down --volumes
```

## Updating Claude Code

The version and its checksums are in `operator/Dockerfile`. For another version, take the checksums from its release manifest once its signature is checked, as [Claude Code's documentation](https://code.claude.com/docs/en/setup) explains.

## Checks

CI builds the images and runs `tests/containers/operator.sh`, which checks these points on real containers: neither the token nor the policy is in the agent's container, the agent reaches the allowed domains only, the daemon serves the agent's container only, and the emergency stop ends both. The connection to an instance and a real task are not covered.
