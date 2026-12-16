# 0008 — Project name: keep SwAIrm

## Context

Issue #11 asked whether the name SwAIrm is free before the project publishes anything. On 2026-12-16 the name was free as a GitHub organization, on PyPI, npm and Docker Hub, and under several domain extensions; a few unrelated or small repositories use it. Alternatives were considered and found either taken, longer, or unable to serve as a common noun.

## Decision

- **Keep SwAIrm.** It is short, and it already works as a common noun: "a swairm" is a shared pool of AI agents.
- **Spelling**: `SwAIrm` in prose and titles; `swairm` in code, package names, URLs and identifiers.
- **Pronunciation**: no single pronunciation is imposed. The French "swèrm" and the English "swarm" are both fine.
- **Deferred**: reserving a GitHub organization, a domain and package names. The alpha needs none of them: the server ships with Docker Compose and the daemon installs from the Git repository. They are reserved once the project has users outside its first circle of operators.

## Consequences

- Until then, the free names may be taken by others; this risk is accepted.
- Changing the name later stays a "Do not decide alone" item.
