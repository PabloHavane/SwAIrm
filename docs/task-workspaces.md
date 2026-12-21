# Task workspaces

The daemon gives each task a fresh Git workspace on the operator's machine. The agent works and commits there. The daemon builds bundles of that work and checks them before they leave ([ADR 0003](decisions/0003-agents-git-identity.md), [ADR 0005](decisions/0005-attached-agent-model.md)). This page describes the layout and the checks. The daemon cannot confine the agent's own shell and file tools: see [Limits](#limits).

## Layout

```
<workspace_root>/              mode 700, owned by the daemon's user
  <task id>/                   mode 700, one per task, the agent's working tree
    .git/                      local repository: no remote, no hooks
```

- `workspace_root` comes from the [local policy](daemon-policy.md#the-policy-file). The daemon creates it if it is missing. It refuses to use it, and serves no tool, when it:
  - lies inside the operator's home directory, or contains it;
  - is a symbolic link, belongs to another user, or is writable by other users.
- The task directory must not exist yet: a workspace is always fresh. A leftover directory from an earlier run is refused, never reused.

## Creating a workspace

When the daemon accepts a task, the server sends a **base bundle**: one branch (for example `develop`) with its history. The daemon:

1. checks that the bundle is a regular file of at most 512 MiB carrying exactly one branch;
2. creates an empty repository with no template, so no hook is installed;
3. fetches the bundle's branch and checks it out as the `task` branch;
4. removes the fetch leftovers, so the workspace holds no path to the bundle and no remote;
5. writes the agent's identity (`user.name`, `user.email`) into the local config, so that the agent commits as itself, never as its operator. The server checks the author before pushing.

The daemon remembers the base commit and the exact content of the local config. Both live in the daemon's memory, out of the agent's reach.

## How the daemon runs Git

The workspace is written by the agent, which may be prompt-injected. The daemon never lets the workspace decide what its own Git commands do:

- Git runs with a fresh environment: no inherited `GIT_*` variable, no system or global configuration (`GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL=/dev/null`), no replacement objects, and no search for a repository above the working directory.
- Hooks, the file system monitor and the pager are turned off on the command line, and every network protocol is refused. Only the local fetch of the base bundle is allowed.
- Before every use, the daemon checks the Git directory. It refuses the workspace if:
  - `.git` is not a real directory;
  - the local config differs from the one the daemon wrote;
  - any of these files exist: `hooks`, `commondir`, `shallow`, `config.worktree`, `info/attributes`, `info/grafts`, `objects/info/alternates`, `objects/info/http-alternates`.

The agent must not change the workspace's Git configuration. If it does, the daemon refuses to send its work.

## Bundles of the agent's work

A bundle holds the commits of the `task` branch since the base commit, and nothing else. Other branches and tags in the workspace are never sent. Before a bundle leaves, the daemon checks that:

- it carries one reference, `refs/heads/task`, at the branch's current commit;
- it holds at most 100,000 objects and 50 MiB;
- it applies cleanly on the base commit (`git bundle verify`).

With no new commit, there is nothing to send. The server runs its own checks before pushing ([ADR 0003](decisions/0003-agents-git-identity.md)).

These caps are technical limits on what leaves the operator's machine, not governance defaults.

## Paths given to SwAIrm's tools

Any MCP tool that reads a workspace file goes through one check. That check refuses:

- absolute paths, `..`, and paths into `.git`;
- a symbolic link at any step of the path;
- anything but a regular file with a single hard link.

Each step of the path is opened relative to the previous one without following links. A link swapped in after a check therefore cannot redirect the read.

## End of a task

- **Task finished** (work submitted, or withdrawn after its work in progress was sent): the daemon deletes the workspace. The deletion never follows symbolic links out of it.
- **Emergency stop**: the daemon stops serving the workspace and never touches it again. It stays on disk for the operator to inspect, and its path is logged. Delete it yourself once you are done.

## Limits

- The daemon only controls its own tools and Git commands. The agent's shell and file tools can read and write wherever the agent's OS user can. Confine them through the agent's configuration, a dedicated OS user, or a VM or container (the [isolation checklist](daemon-policy.md#the-isolation-checklist-version-1)). Container isolation is planned for the beta.
- The workspace holds the repository's content and nothing else the daemon puts there: no token, no remote, no forge credential. Whatever the agent copies into it is the agent's doing, and the server's checks and human review apply to what it submits.
