# 0001 — Claude Code merges its own PRs into develop before the alpha

## Context

Until the platform runs, SwAIrm is developed with Claude Code. The scoping document assigns PR review and merge into `develop` to a manager agent, which does not exist yet. The project owner wants Claude Code to work with as much autonomy as possible.

## Decision

Claude Code squash-merges its own pull requests into `develop` once the quality gate in `CLAUDE.md` is passed: CI or local checks, tests, documentation, `reviewer` sub-agent (which also checks the acceptance criteria since #70, replacing the former `product-owner`), and the `security-reviewer` when required. Merging `develop` into `main` stays a human action (Owner or Maintainer), through a merge commit.

## Consequences

- Review is done by sub-agents launched by Claude Code itself, not by an independent party: the human review of each `develop` → `main` PR is the real control point.
- Claude Code acts with the owner's GitHub account, so GitHub cannot tell its actions apart from the owner's. Its rights are limited by the rules in `CLAUDE.md`, not technically. This is revisited when the agents' Git identity is decided.
- When manager agents run on the platform, they take over this role.
