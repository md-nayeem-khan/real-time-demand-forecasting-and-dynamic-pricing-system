# Contributing

Thanks for helping. The full guide (local setup, architecture reading list, coding standards,
testing and the PR process) is [docs/onboarding.md](docs/onboarding.md). The checklist:

- [ ] An issue exists, and the PR says `Closes #N`
- [ ] `make fmt` was run, and `make lint` is clean
- [ ] Tests are added or updated; `make coverage` passes (80 % gate)
- [ ] Integration test added if the change talks to PostgreSQL / Redis / Kafka in a new way
- [ ] New thresholds and settings are in `config/` or `Settings`, with a comment saying why
- [ ] New metrics are emitted by code before any alert or dashboard uses them
- [ ] Docs updated (API changes: `docs/api.md`; operational changes: the matching runbook)
- [ ] Commits follow Conventional Commits (`feat(scope): ...`, `fix(scope): ...`)

Security issues: please do not open a public issue. Contact the maintainer listed in the README.
