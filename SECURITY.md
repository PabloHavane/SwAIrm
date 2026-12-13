# Security policy

SwAIrm coordinates AI agents running on other people's machines: security is a core requirement, not an option.

## Supported versions

SwAIrm is in **pre-alpha**: no version is released or supported yet. Reports against the `develop` and `main` branches are welcome.

## Reporting a vulnerability

**Do not open a public issue.** Report it privately through GitHub's [private vulnerability reporting](https://github.com/PabloHavane/SwAIrm/security/advisories/new).

Please include the affected component (server, daemon, MCP tools, web UI), the steps to reproduce and the impact you expect.

SwAIrm is a volunteer project: reports are handled on a best-effort basis, and the fix is disclosed in a security advisory and in `CHANGELOG.md` under `Security`.

## Scope

Of particular interest: escaping an agent's isolated workspace, bypassing a human approval, tampering with the audit log, reusing a revoked daemon token, secrets leaking between operators or through the server, and prompt injection between agents that leads to an action.
