## What changed

<!-- One or two sentences. Link the issue. -->

## Checks

- [ ] Lint, types and tests pass for the part I touched (`app/` and/or `integration/`)
- [ ] A fixture or test covers the bug or behaviour (required for every bug fix)
- [ ] `CHANGELOG.md` updated
- [ ] User-facing text says "app", not "add-on"

## Release PRs only: hardware gate

Paste the table from `docs/hardware-gate/<version>.md`. A failed row blocks the release.

A release is two PRs (CONTRIBUTING, *Branches and releases*): this one bumps the release version and leaves `version` in `app/dashcam_sync/config.yaml` alone; after the Release workflow has run, a second PR sets that `version` so the app store offers the update.
