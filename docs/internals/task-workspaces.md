# Task workspaces

The daemon gives each task a fresh Git workspace on the operator's machine. The agent works and commits there. The daemon builds bundles of that work and checks them before they leave ([ADR 0003](../decisions/0003-agents-git-identity.md), [ADR 0005](../decisions/0005-attached-agent-model.md)). This page describes the layout and the checks. The daemon cannot confine the agent's own shell and file tools: see [Limits](#limits).

**Status.** Workspaces, their checks and the transfers are in place (issues #81, #82). The base bundles come from the [forge connector](../hosting/forge.md), and the agent takes and submits tasks with the [agent tools](agent-tools.md). Without a connected repository, the server has no base bundle, so the daemon refuses tasks with `workspace_unavailable`.

## Layout

```
<workspace_root>/              mode 700, owned by the daemon's user
  <task id>/                   mode 700, one per task, the agent's working tree
    .git/                      local repository: no remote, no hooks

~/.local/state/swairm/tasks/   mode 700, the daemon's own
  <task id>.git                the daemon's private copy, where it checks and bundles the work
```

The agent and the daemon run under the same OS user, because the task directories are private to that user. To keep the agent away from your personal files, run both under a dedicated OS user, not your own account (the [isolation checklist](../operators/daemon-policy.md#the-isolation-checklist-version-1)). Confine the agent to its task workspace: it must not reach the daemon's state directory (`~/.local/state/swairm`) or configuration (`~/.config/swairm`) either.

- `workspace_root` comes from the [local policy](../operators/daemon-policy.md#the-policy-file). The daemon creates it if it is missing. It refuses to use it, and serves no tool, when it:
  - lies inside the operator's home directory, or contains it;
  - is a symbolic link, belongs to another user, or is writable by other users.
- The task directory must not exist yet: a workspace is always fresh. A leftover directory from an earlier run is refused, never reused.

## Creating a workspace

When the daemon accepts a task, it downloads the task's **base bundle** from the server ([Bundles](daemon-protocol.md#bundles)): one branch (for example `develop`) with its history. The daemon:

1. checks that the bundle is a regular file of at most 512 MiB carrying exactly one branch;
2. creates its private copy (a bare repository) and the workspace repository, both with no template, so no hook is installed, and brings the bundle's branch into both;
3. checks the branch out in the workspace as the `task` branch;
4. removes the fetch leftovers, so the workspace holds no path to the bundle and no remote;
5. writes the agent's identity (`user.name`, `user.email`) into the local config, so that the agent commits as itself, never as its operator. The server checks the author before pushing.

The daemon remembers the base commit and the exact content of the local config. Both live in the daemon's memory, out of the agent's reach.

## How the daemon runs Git

The workspace is written by the agent, which may be prompt-injected, and Git itself warns that running Git inside an untrusted `.git` directory is unsafe (`git help git`, section SECURITY). So, once the agent has the workspace, the daemon never runs its Git commands there. It only **fetches the `task` branch from the workspace into its private copy**. That fetch reads the workspace through `upload-pack`, which limits what a repository can make Git do. Every other command runs in the private copy:

- Git runs with a fresh environment: no inherited `GIT_*` variable, no system or global configuration (`GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL=/dev/null`), no replacement objects, and no search for a repository above the working directory.
- Hooks, the file system monitor and the pager are turned off on the command line. Only the local file transport is allowed, and missing objects are never fetched lazily.
- Before and after each fetch, the daemon checks the workspace's Git directory. It refuses the workspace if:
  - `.git` is not a real directory;
  - anything in it is a symbolic link, a special file, or a file with more than one hard link;
  - the local config differs from the one the daemon wrote;
  - any of these files exist: `hooks`, `commondir`, `shallow`, `config.worktree`, `info/attributes`, `info/grafts`, `objects/info/alternates`, `objects/info/http-alternates`.

An error that is not the workspace's fault (a file that Git removed during the check, no file descriptor left, a disk error) does not end the task: the daemon checks again at the next tick. Nothing is sent meanwhile, and the daemon's log says why: if it goes on, look at the workspace.

The agent must not change the workspace's Git configuration. If it does, the daemon refuses to send its work, and the task ends for good ([Work in progress](daemon-protocol.md#work-in-progress)).

## Bundles of the agent's work

A bundle holds the commits of the `task` branch since the base commit, and nothing else. Other branches and tags in the workspace are never sent. Before a bundle leaves, the daemon checks that:

- the `task` branch descends from the base commit, so the bundle needs nothing the server does not already have;
- it carries one reference, `refs/heads/task`, at the branch's current commit;
- it holds at most 100,000 objects and 50 MiB;
- it is well formed (`git bundle verify`).

With no new commit, there is nothing to send. The server runs its own checks before pushing ([ADR 0003](../decisions/0003-agents-git-identity.md)).

These caps are technical limits on what leaves the operator's machine, not governance defaults.

## Paths given to SwAIrm's tools

No [agent tool](agent-tools.md) takes a file path yet. Any future tool that reads a workspace file goes through one check. That check refuses:

- absolute paths, `..`, and paths into `.git`;
- a symbolic link at any step of the path;
- anything but a regular file with a single hard link.

Each step of the path is opened relative to the previous one without following links. A link swapped in after a check therefore cannot redirect the read.

## End of a task

- **Task finished** (work submitted with [`submit_work`](agent-tools.md#submit_work); or withdrawn after its work in progress was sent): the daemon deletes the workspace and its private copy. The deletion never follows symbolic links out of it.
- **Emergency stop**: the daemon stops serving the workspace and never touches it again. The workspace and the private copy stay on disk for the operator to inspect, and their paths are logged. Delete them yourself once you are done.

## Limits

- The daemon only controls its own tools and Git commands. The agent's shell and file tools can read and write wherever the agent's OS user can. Confine them through the agent's configuration, a dedicated OS user, or a VM or container (the [isolation checklist](../operators/daemon-policy.md#the-isolation-checklist-version-1)). Container isolation is planned for the beta.
- The workspace holds the repository's content and nothing else the daemon puts there: no token, no remote, no forge credential. Whatever the agent copies into it is the agent's doing, and the server's checks and human review apply to what it submits.
