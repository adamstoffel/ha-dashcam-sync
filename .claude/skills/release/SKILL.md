---
name: release
description: Release a new version of ha-dashcam-sync (app and integration together), or change anything that carries a version - the integration's manifest.json, the app's __init__.py, app/pyproject.toml, or `version` in app/dashcam_sync/config.yaml. Use when asked to bump, release, publish or ship a version, when editing those files, and when Home Assistant does not offer an update that was released. A release is two pull requests with the Release workflow between them; the second sets config.yaml's version and is required.
---

# Release a version (ha-dashcam-sync)

The app and the integration share one CalVer version (`YYYY.M.patch`, betas `YYYY.M.patchbN`). There are two kinds of version, and they move at different times.

| Version | Where | Moves when |
| --- | --- | --- |
| Release version | `custom_components/dashcam_sync/manifest.json`, `app/dashcam_sync/src/dashcam_sync/__init__.py` (`__version__`), `app/pyproject.toml` | In the version-bump PR, all three together |
| App store version | `version` in `app/dashcam_sync/config.yaml` | Only in its own PR, **after** the Release workflow has published the images |

The Supervisor offers an app update as soon as it sees a new `version` in `config.yaml` on `main`, and pulls `ghcr.io/adamstoffel/dashcam-sync-app-{arch}:<version>` at once. If the image does not exist yet, users get "not found" (this happened with 2026.11.0b2). So the store version may lag the release version, never lead it.

## The steps, in order

1. **Version-bump PR.** Bump the three release-version files together and add the root `CHANGELOG.md` section. Do **not** touch `version` in `config.yaml`. A stable version also needs `docs/hardware-gate/<version>.md` with a passing matrix. Merging releases nothing.
2. **Release workflow.** It runs only by hand: Actions › **Release** › *Run workflow* on `main`. You may only start it when the user has asked for a release; it publishes signed images and a GitHub release that cannot be taken back. Through the API: `gh api -X POST repos/adamstoffel/ha-dashcam-sync/actions/workflows/release.yml/dispatches -f ref=main` (add `-f 'inputs[version]=X'` to name it). It gates the versions and the hardware gate, refuses an existing release, re-runs CI, pushes and signs both images, then creates the GitHub release and the tag.

   If a job fails, read the run to see which one; the GitHub release is the dividing line.
   - **Before *github-release*:** nothing is offered anywhere. Fix the cause and dispatch again.
   - **From *github-release* on:** the release and its tag exist and HACS has the integration, so a fresh run stops at "is already released". Re-run only the failed jobs: `gh api -X POST repos/adamstoffel/ha-dashcam-sync/actions/runs/<run id>/rerun-failed-jobs`.
   - **Only the last job failed:** it only writes the summary, so do step 3 by hand.
3. **App store PR. Required: the release is not finished without it.** Do it once the run is green. The run's last job, *Next step: offer it in the app store*, writes the commands to the run summary:
   ```sh
   git fetch origin
   git switch -c store-<version> origin/main
   python scripts/check_versions.py --set-store v<version>
   git commit -am "Offer <version> in the app store"
   git push -u origin store-<version>
   ```
   Open the PR and merge it once CI is green. In a session limited to one working branch, make that branch's only change the `config.yaml` line.

   Until it merges, Home Assistant does not offer the app update. Anyone who updates the integration then gets the "app is a different release" repair. Tell the user it is pending; do not report the release as done.

## What enforces the order

- `python scripts/check_versions.py`, in CI: the release versions agree, and `config.yaml` is not ahead of them. With a tag, the release version equals it.
- CI *Versions agree, scripts work* → *The app store offers only published images*: runs `docker buildx imagetools inspect` on every image `check_versions.py --store-images` lists. A `config.yaml` bumped in the version-bump PR therefore fails CI, because its images do not exist yet.
- The release workflow never writes to `main`, and needs no deploy key, secret or ruleset bypass. Do not add one.
- `scripts/tests/test_scripts.py` runs the store step's shell as the workflow does. Change the step and its tests together.

## HACS and betas

Every release so far is a GitHub *prerelease* (a beta). HACS hides prereleases unless the repository's **Pre-release** switch is on. HACS calls this the `switch.<name>_pre_release` entity of the repository's device; it is disabled by default. With the switch off and no stable release, HACS offers the newest **commit on `main`** (a hash such as `8ee1e4a`) as an update. That is not a release; installing it can pair the integration with an app version the store does not offer. The fix is the user's Pre-release switch (`docs/troubleshooting.md`). No `hacs.json` key changes it, and only the first stable release ends it for everyone.

## Before saying a release is done

- The Release run is green, and `gh api repos/adamstoffel/ha-dashcam-sync/releases/tags/v<version>` exists.
- The app store PR is merged, and `python3 scripts/check_versions.py` on `main` says the app store offers `<version>`.
- Then ask the user to check their install: **Settings › Apps** offers the app update, and HACS offers the integration's (with Pre-release on for a beta).
