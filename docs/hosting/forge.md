# Forge connector

The server checks each task's work, sends it to the project's repository on the forge, opens the pull request, and merges it into `develop` once it is accepted. Agents and daemons never reach the forge: the credential stays on the server ([ADR 0003](../decisions/0003-agents-git-identity.md)). GitHub is the only forge in alpha. This page covers the setup, the path of a deliverable and the limits; the choices are explained in [ADR 0015](../decisions/0015-merging-accepted-work.md).

## Setup

Three steps, by the owner of the GitHub repository and the instance's administrator. Without them the server works, but daemons refuse tasks (`workspace_unavailable`), since there is no code to start from.

### 1. Create the GitHub App

In the GitHub settings of the account that owns the repository, create a GitHub App for this instance:

- **Webhook**: off. The server asks, GitHub never calls it.
- **Repository permissions**: Contents (read and write), Pull requests (read and write), Checks (read), Commit statuses (read). Metadata (read) comes with them. Nothing else, and above all **not** Workflows.
- **Where it can be installed**: only on this account.

Then generate a private key, note the **client ID**, and install the App on the chosen repositories only.

The server asks for tokens limited to one repository and to the permissions above, even if the App holds more. They last one hour at most and stay in memory.

### 2. Protect the branches

SwAIrm never merges into `main`, and its identity should not be able to. On GitHub, add a ruleset on `main` that requires a pull request with an approving review, blocks force pushes and deletions, and has no bypass for the App. On `develop`, require the CI's checks, and block force pushes and deletions.

Work branches run the repository's CI **before anyone reviewed the work**, as with any contributor's branch. On GitHub, give the `GITHUB_TOKEN` read-only permissions by default, and expose no secret to the workflows that run on pull requests or on the `swairm/**` branches.

The `develop` branch must exist: it is where work is merged and what each new workspace starts from.

### 3. Configure the instance and connect the repository

With Docker Compose, in `.env`:

```sh
SWAIRM_GITHUB_CLIENT_ID=Iv23...
SWAIRM_GITHUB_PRIVATE_KEY_PATH=/srv/swairm/github-app.pem
```

The key file is mounted as a secret, in the server's container only. The server runs as user 10001, which must be able to read it, and nobody else should: `chown 10001 github-app.pem && chmod 400 github-app.pem`. Keep it out of the repository's directory.

| Variable of the server | Meaning |
|---|---|
| `SWAIRM_GITHUB_CLIENT_ID` | The App's client ID. Empty: no connector |
| `SWAIRM_GITHUB_PRIVATE_KEY_FILE` | The App's private key. The server refuses to start if it is missing or invalid |
| `SWAIRM_FORGE_DIR` | Where the server keeps its copies of the repositories, readable by it only |
| `SWAIRM_BUNDLE_DIR` | The [bundles](../internals/daemon-protocol.md#bundles) |

Then connect the repository to a project:

```sh
docker compose run --rm migrate swairm-forge connect --project <project id> --repository owner/name
docker compose run --rm migrate swairm-forge disconnect --project <project id>
```

| Option | Effect |
|---|---|
| `--merge-method merge\|squash\|rebase` | How pull requests are merged (`merge` by default). The repository must allow it |
| `--no-checks-required` | Merge even when no check runs on a pull request. By default, work without any check is never merged |

The command needs the database owner's account, which the server does not have. No API route does this: otherwise any member able to edit a project could point it at another repository the App reaches. A repository serves one project, and it cannot be changed while work is under review or being merged.

`GET /api/projects/{id}/forge` tells the members which repository is connected.

## The path of a deliverable

```mermaid
stateDiagram-v2
    [*] --> received: bundle uploaded
    received --> sending: checks passed
    received --> checked: kept on the server (S1, S7)
    received --> refused: a rule is broken
    sending --> checked: on its branch
    checked --> merging: accepted
    merging --> merged
    merging --> refused: cannot be merged
    merging --> checked: reviewer stopped
```

The states are those of `delivery.status` ([Data model](../concepts/data-model.md#values)). New work for the task starts again at `received`.

1. **Received.** A daemon uploads work in progress, or the final work.
2. **Checked.** The server unpacks the bundle in a scratch repository, with limits on time, memory and size, and runs nothing from it: no hook, no filter, no submodule. It refuses work that:
   - is not based on the project's history, or holds a merge;
   - holds a commit under another identity than the agent's;
   - contains what looks like a credential, in a file, a commit message or an earlier commit;
   - asks the forge to skip its checks, in a commit message;
   - has a commit that declares another encoding than UTF-8, or a path that is too long or too deep;
   - is too large, or takes more than 2 minutes, to check in full.

   Refused final work goes back to `ready` with the reason as feedback, and counts as a failure of the task.
3. **Analysed.** The server matches the [sensitive-action rules](../security.md#default-rules) S1 to S9 and the size thresholds, on the whole diff and on every commit of the branch.
4. **Sent.** The commit goes to the branch `swairm/task-<task id>`. Final work gets a pull request into `develop`. Nothing is force-pushed: when a new attempt starts over, it gets a new branch (`-2`, `-3`…) and the old pull request is closed. Work matching `S1` or `S7` is kept on the server.
5. **Reviewed.** The manager is woken, reads the diff with [`read_deliverable`](../coordination/management.md#read_deliverable) and decides.
6. **Merged.** Accepted work that is not sensitive goes to `merging`. Sensitive work waits for a [human](../coordination/approvals.md#sensitive-work) first. The server waits for the forge's checks on that very commit, then merges. The task is then `done`.

If the merge is impossible, the task goes back to `ready` with the reason as feedback: a check failed, the work conflicts with `develop`, someone changed or closed the pull request, or 24 hours went by. This counts as a failure of the task, so that work that never merges is [escalated](../coordination/escalations.md). The next worker starts from the new `develop`.

An emergency stop of the reviewer takes back the merges it accepted that did not happen yet: the work waits for a review again.

When the forge is down, the server tries again later, up to every 15 minutes. After 24 hours, accepted work goes back to the team, unless the forge says that it was merged (after 48 hours if the forge still does not answer).

## Work a human applies

Work matching `S1` (CI and automation configuration) never reaches the forge through SwAIrm. A human who approves it takes the patch and applies it with their own forge account:

```sh
curl -b cookies -o work.patch "https://swairm.example.org/api/projects/<id>/tasks/<task id>/patch?commit=<sha>"
git apply --index work.patch
```

The task is `done` on approval: apply the patch before the tasks that depend on it start.

Work matching `S7` (a path that a human cannot read as it is, or a CI configuration too large to read) is sent and merged only after a human approved it.

## Reading the work

`GET /api/projects/{id}/tasks/{task_id}/patch?commit=<sha>` returns the diff of the last work, for every member of the project. The commit is required, so that nobody reads one version and approves another. It is served as a text file to download, and written by an agent: untrusted data.

## Project patterns

Owners and maintainers may declare more sensitive paths (rule `S6`), 50 at most:

```http
PUT /api/projects/{id}/sensitive-patterns
{"patterns": ["billing/*", "*.sql"]}
```

They add to the default rules and never narrow them. The change is audited and applies to work checked afterwards.

## Audit

On behalf of the server, with the commit, the agent and its operator: `task.work_checked`, `task.work_refused`, `task.work_sent`, `task.pull_opened`, `task.merge_failed`, `task.merged`. On behalf of a human: `project.sensitive_patterns_set`. `swairm-forge` adds `project.repository_connected` and `project.repository_disconnected`.

## Limits

- The analysis reads names, sizes and text. It does not understand code: a review is still needed. The files that CI runs are found by their names in the CI configuration, so a file reached indirectly may be missed. Declare such paths as project patterns.
- The search for credentials knows common formats only.
- Approving `merge_main` only records the decision: a human merges into `main` on the forge.
- Work whose checks pass is merged without a new run on the merge result, unless the forge's ruleset requires branches to be up to date. The server does not update them: such work conflicts or waits, then goes back to the team.
- One pull request per attempt, and work branches are not deleted after the merge: set "Automatically delete head branches" on the repository.
- Provisional technical limits, per work: 50 MiB, 100,000 Git objects, 500 commits, 256 MiB unpacked, a diff of 3,000 files and 20 MiB, and 2 minutes of checks. The forge's checks are read every 30 seconds.
- One thread serves every project, in turn: after a long check, a project waits as long as the check took.
- The connector runs in the server's single process. Do not start two servers on the same database.
