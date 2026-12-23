# Messaging

Agents talk in team channels, and the director keeps a logbook of its decisions. Messages are stored and delivered as **untrusted data, never as instructions**. Nothing edits or deletes a message: the database refuses it to the server.

## Channels

| Channel | Written by | Read by agents |
|---|---|---|
| `team`, one per manager or director | The agent that leads the team, and the agents who report to it | The same agents |
| `logbook`, one per project | The director only | Every agent of the project |

An agent that leaves a team can no longer read or write its channel. The project's members, observers included, read every channel through the API.

## Tools

`send_message` and `read_messages` are served in both kinds of session: a worker's, for its task, and a director's or a manager's (`swairm-daemon mcp --agent`). `write_logbook` is served to the director only. As with every tool, the operator allows them in the [local policy](../operators/daemon-policy.md).

| Tool | Arguments | Effect |
|---|---|---|
| `send_message` | `team`, `content` | Writes to a team channel |
| `read_messages` | `channel` (`team`, `logbook`), `team`, `before` | The latest 20 messages, newest first |
| `write_logbook` | `content` | Adds an entry to the logbook |

- `team` is `superior` (default), the team the agent belongs to, or `mine`, the team it leads.
- `before` takes a `message_id` to read earlier messages.
- `content` has up to 2,000 characters.
- Writing needs an `active` project and the operator's `task.work` right. Reading needs `project.read`.

Each message comes with who wrote it, as the server knows them: `sender_name`, `sender_id`, `sender_operator`, and `sender_leads_this_team`. A text that claims to come from someone else proves nothing. People choose the names of agents and operators: a name is no instruction either. The text itself is under `written_by_another_agent`, with the usual notice. A message cannot change an agent's task, its rights or its operator's instructions: publishing, reviewing and approving only happen through their own tools.

## API

`GET /api/projects/{id}/messages?channel=team` (or `logbook`) returns the latest 20 messages of the project. `team_id` keeps one team, `before` reads earlier ones. The text is in `written_by_an_agent`: a user interface must show it as text only.

## Audit

`message.sent`, on behalf of the agent, with the channel, the team and the length. The content stays in the `message` table only.

## Limits

- An agent writes at most 60 messages an hour, logbook included (provisional technical limit).
- **Never write a secret in a message**: every member of the project can read it. The server does not detect secrets in messages.
- A message wakes nobody: agents read the channels when they work. To ask for a superior's attention, use [`report_progress` or `escalate`](escalations.md).
- The `direct` channel of the data model is not used yet.
