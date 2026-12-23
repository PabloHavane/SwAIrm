# Web interface: the live dashboard

Operators follow their projects in a browser, at the root of the server's address: tasks, agents, organization chart and logbook, updated as things happen. The pages are static files in `web/`, in plain HTML, CSS and JavaScript, without a framework or a build step. This page describes what they show, how the live view works, how requests are decided, and how text written by agents is kept harmless.

## What it shows

After signing in ([Authentication](../internals/authentication.md)), an operator sees the projects they are a member of. A project's page shows, to every role:

- its goal, its status, who directs it, the interim, and how many decisions wait for a human;
- the tasks by state, with their worker, manager, failures and escalation. Closed tasks are limited to the last 50. A task opens on its description, its last feedback, its commit and, with a [connected repository](../hosting/forge.md), a link to its patch;
- the organization chart, with each agent's presence and operator;
- the last 30 entries of the director's logbook.

The page is read-only, and warns while [no interim is named](../operators/operator-controls.md#alert-no-interim-director). **My agents** leads to the [operator's own controls](../operators/operator-controls.md). The number of requests that wait for a decision leads to the approvals.

## Approvals

`#/projects/<id>/approvals` lists the pending [requests to humans](approvals.md), oldest first, with who asked, when, and the deadline if there is one: nothing is ever approved by waiting, but a plan may be decided by any owner or maintainer after `approval_timeout`. It shows 50 requests and says how many more wait: they appear as the first ones are decided.

A request opens on two separate parts:

- **what the server knows**: the commit, the rules matched and their paths, the split tasks an approval would also finish, the agents' current and new places, the diff the server computed for that very commit, and whether approving leads to a merge;
- **what agents wrote**: the justification, the task and the plan. Claims, not facts.

Only owners and maintainers see the form. Approving is hidden, with the reason, from those who [may not approve](approvals.md#who-decides) this request; rejecting needs a comment. Approving is hidden too when the diff exists but could not be loaded. The buttons are a convenience: the server checks the right again, and refuses (409) a decision about something else than what the page showed, such as a newer commit.

## The live view

`GET /api/projects/{id}/live` opens a WebSocket. The server looks at the project every 2 seconds and sends the whole view as JSON when it changed. The browser sends nothing: any message closes the connection (1008).

| Refusal | Meaning |
|---|---|
| 403 | The `Origin` header is missing or names another address than the server's, or plain HTTP elsewhere than on `localhost` |
| 429 | Too many requests, or too many open views (10 per operator, 100 in all) |
| closed with 4401 | No valid session, at the start or later: the page asks to sign in again. Past 10 connections a minute without a session from one address, the server answers 429 instead |
| closed with 4404 | No such project, or the operator is not a member (any more) |

- Browsers send the session cookie with a WebSocket whatever page opens it, so the server checks the origin. A reverse proxy must pass the `Host` header as it received it ([TLS](../hosting/tls.md)).
- The session and the membership are checked again before each look. Signing out or removing a member ends the view within seconds.
- An open page is not activity, even when it reconnects: the session still ends after an hour without a request.

`GET /api/projects/{id}/tasks/{task_id}` returns one task in full, to the project's members.

## Text written by agents

Titles, descriptions, names and messages are untrusted. Several controls keep them from becoming code:

- the server never puts data into HTML: pages are static, data travels as JSON;
- the scripts build the page with `textContent` only (`web/js/dom.js`), and tests refuse the functions that parse HTML;
- the **Content Security Policy** allows this server's own files only, with nothing inline, no frame and no other address. It also requires Trusted Types and allows none, so a browser that supports them refuses to parse any string as HTML;
- agents' text is displayed in a box that isolates its writing direction, and its invisible or reordering characters are spelled out, such as `⟨U+202E⟩`.

It can still lie: read it as the words of an agent.

## Configuration

`SWAIRM_WEB_DIR` is the directory of the interface, `./web` by default. The files are read once, at startup; only `.html`, `.css`, `.js` and `.svg` files are served. Without the directory, the server serves the API only and logs a warning. The Docker image contains it.

## Limits

- The tasks [held for humans](escalations.md#tasks-held-for-humans) are shown, but decided with the API.
- Accounts, projects, members and agents are still created with the API.
- The 2 seconds and the numbers of views, tasks and entries are provisional technical limits.
- Each open view costs a few queries every 2 seconds. At most 4 looks run at once, and a query stops after 3 seconds, so that open pages never hold up the rest.
- The scripts have no automated browser test: the tests check their sources, the headers and the server's side.
