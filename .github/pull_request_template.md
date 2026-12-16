## Summary

<!-- What changes and why, in a few lines. Title in Conventional Commits format. -->

Closes #
<!-- No issue? State the bootstrap exception from CLAUDE.md instead. -->

## Sensitive paths

<!-- Paths matching rules S1 to S9 of docs/security.md (CI, dependencies, agent instructions, build files…), or "None". Any match requires the security-reviewer. -->

## Quality gate

- [ ] CI is green (or lint and tests run locally under the bootstrap exception)
- [ ] Tests added or updated; security rules touched have explicit tests
- [ ] Documentation added or updated in `docs/`, indexed in `docs/README.md`
- [ ] `CHANGELOG.md` updated (user-facing changes)
- [ ] `reviewer` verdict: no open `(blocking)` finding
- [ ] `security-reviewer` verdict: no open `(blocking)` finding, or not required (no `security` label, no S1–S9 path)
- [ ] `product-owner` verdict: accepted
- [ ] No "Do not decide alone" item settled without the user
