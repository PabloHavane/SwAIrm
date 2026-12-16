# 0008 — Project name: keep SwAIrm

## Context

Issue #11 asked whether the name SwAIrm is free before the project publishes anything. Checks run on 2026-12-16:

| Where | Finding |
|---|---|
| GitHub repositories | Four other repositories use the name. [CodingNinja/swairm](https://github.com/CodingNinja/swairm) is close to this project: a Go orchestrator of parallel Claude Code agents, Apache-2.0, 2 stars, active. [Pheonix-Studio-cat/SWAiRM](https://github.com/Pheonix-Studio-cat/SWAiRM) is an "AI swarm", AGPL-3.0, idle since October 2026. The other two are unrelated (a robot swarm simulator, an empty repository). |
| GitHub user or organization `swairm` | Free. |
| PyPI (`swairm`, `swairm-server`, `swairm-daemon`, `swairm-shared`), npm, Docker Hub | Free. |
| Domains | `swairm.com` registered since 2023, with no active site found. `swairm.org`, `swairm.io`, `swairm.ai` not registered according to whois. |
| Trademarks | No "swairm" mark found by a web search; the closest is "SWAIR" (hair care, USPTO 88728373). This is not a formal search of the EUIPO, INPI or USPTO registers. |

About twenty alternatives were checked the same way. Short names are almost all taken, and several names in the same niche (HiveWard, hivewright, hivemoot, commonswarm) are already used by projects similar to this one. The best alternatives were SwarmWarden (free, but long, and cannot serve as a common noun) and Aiary (short, but often read as "AI diary").

## Decision

- **Keep SwAIrm.** It is short, and it already works as a common noun: "a swairm" is a shared pool of AI agents.
- **Spelling**: `SwAIrm` in prose and titles; `swairm` in code, package names, URLs and identifiers.
- **Pronunciation**: no single pronunciation is imposed. The French "swèrm" and the English "swarm" are both fine.
- **Deferred**: reserving a GitHub organization, a domain and PyPI names. The alpha needs none of them: the server ships with Docker Compose and the daemon installs from the Git repository. They are revisited if the project is used beyond its first circle of operators.

## Consequences

- The homonym CodingNinja/swairm, in the same niche, may cause confusion in searches. This is a visibility risk, not a legal one, and is accepted: the README states what sets this project apart (multiple operators, human supervision).
- If the project grows, the free names (GitHub organization, `swairm.org` or `.dev`, PyPI) may be taken in the meantime; this risk is accepted.
- Changing the name later stays a "Do not decide alone" item.
