# 0004 — Agent providers' terms: API key by default, subscription as an explicit operator opt-in

Status: narrowed by [ADR 0005](0005-attached-agent-model.md): applies only to a future launched mode.

## Context

Issue #7: may an operator's subscription be driven by a SwAIrm daemon? SwAIrm runs the provider's own, unmodified CLI on the operator's machine, signed in with the operator's own account; SwAIrm never sees the credentials. Official terms were read in December 2026. This is not legal advice.

**Claude Code (alpha target)**, [Legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) and [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) (effective 2025-10-08):

- Permitted: the restrictions do not "prevent an end user from signing in to the unmodified Claude Code binary with their own Claude subscription".
- Forbidden, and not done by SwAIrm: third parties offering Claude.ai login, routing requests "through Free, Pro, Max, or Ultra plan credentials on behalf of their users", or collecting, storing or intermediating credentials.
- Grey area 1: Consumer Terms §3.7 forbids access "through automated or non-human means" except "via an Anthropic API Key or where we otherwise explicitly permit it". Neither text says whether a daemon dispatching tasks to `claude -p` is covered.
- Grey area 2: plan limits "assume ordinary, individual usage of Claude Code and the Agent SDK". Anthropic may enforce "without prior notice".

**Other closed-model CLIs**, for later adapters (partially read, to be re-checked):

| CLI | Subscription in automation | Notes |
|---|---|---|
| OpenAI Codex CLI | Documented as an advanced path | "Do not use this workflow for public or open-source repositories"; API keys are the recommended default for automation ([non-interactive mode](https://learn.chatgpt.com/codex/non-interactive-mode), [auth](https://learn.chatgpt.com/docs/auth)) |
| Google Gemini CLI | Forbidden for third-party tools using its Google login | Running the CLI itself from a script is not addressed ([terms and privacy notice](https://github.com/google-gemini/gemini-cli/blob/main/docs/resources/tos-privacy.md)) |
| GitHub Copilot CLI | Programmatic mode documented, consumes AI credits | Individual subscriber terms not read ([about Copilot CLI](https://docs.github.com/en/copilot/concepts/agents/about-copilot-cli)) |
| Mistral Vibe CLI | Not addressed in what was read | Mistral account or API key ([README](https://github.com/mistralai/mistral-vibe)) |

Every provider allows its own CLI with the user's own account and forbids third-party reuse of subscription credentials; API keys are the clear path for automation.

## Decision

Option C, for every agent CLI:

- **API key by default.** The daemon runs each agent CLI with an API key under the provider's commercial or API terms.
- **Subscription as an explicit opt-in** in the daemon's local policy, set by the operator only (the server cannot set it), with a warning that quotes the provider's terms and the risks. It is offered only for a CLI whose terms do not forbid it.
- **SwAIrm never handles provider credentials**, in either mode: the provider's CLI manages them on the operator's machine. They never reach the server or other operators.
- **Each new CLI adapter** re-checks its provider's terms in its own issue before it ships. Codex CLI's subscription mode is excluded for open-source repositories, including SwAIrm.
- For the alpha, only Claude Code is concerned.

## Consequences

- The default configuration stays within published terms; operators who opt in to a subscription accept a possible account suspension without notice.
- An operator whose account is suspended loses their agent mid-task: requeue and regular work-in-progress pushes cover it.
- Operator docs must explain both modes and the cost of API keys (tracked in #36); the opt-in setting belongs to the local policy (#23) and the Claude Code adapter (#24).
- The grey area is to be cleared in the beta (#42): written clarification from providers, then this ADR is confirmed or superseded.
