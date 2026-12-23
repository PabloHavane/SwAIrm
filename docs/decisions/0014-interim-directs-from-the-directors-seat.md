# ADR 0014: The interim directs from the director's seat

- Status: accepted
- Date: 2026-12-23

## Context

When the director goes offline, its role passes to the interim that the lead owner designated, and comes back when the director does ([Governance](../concepts/governance.md)). Issue #31 implements it. Tasks and team members point to the director's place in the chart (`task.manager_id`, `project_agent.reports_to_id`), and the interim may already lead a team of its own.

## Decision

- **The chart does not change.** `project.direction` says who directs: `director`, `interim` or `none`. While it is `interim`, the server lets the designated agent act from two places: its own and the director's.
- **Only the designated interim takes over**, and only with its operator's consent, as for a manager. The server does not choose another agent when it is missing: nobody would have given it that power. The project then goes on standby.
- **Every check reads the seat again** under the audit log's lock, when an agent asks and when a human approves.
- **Wakes are signalled, then fetched.** The server sends the daemon a signal without content over the WebSocket. The agent's own call fetches the events, so they are marked as delivered only when they are asked for.

## Alternatives

- **Moving the role in the chart** (the interim becomes the director): every task and team member would move twice, the merged team could exceed `max_direct_reports`, and a short network cut would rewrite the chart.
- **A second session for the director's place**: the interim's operator would have to start it at the moment of the change, which is not automatic.

## Consequences

- Coming back is immediate and loses nothing.
- Code that asks "which tasks are mine" uses `seat_of`, never the agent's id alone.
- The designation of an interim now needs its operator's consent first (409 otherwise).
