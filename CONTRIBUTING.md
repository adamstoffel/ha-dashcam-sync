# Contributing

Thanks for helping. The most valuable contribution is **a driver for a camera family that is not supported yet**.

## Layout

One repository serves both install paths: the root `repository.yaml` makes it an app repository (the Supervisor finds `app/dashcam_sync`), and the root `hacs.json` with `custom_components/` makes it an integration repository for Home Assistant's Marketplace (what HACS became in 2026.11; the file keeps its HACS name, and CI's *HACS validation* job runs the Marketplace's validator, `hacs/action`).

| Directory | Contents |
| --- | --- |
| `app/` | The Home Assistant app: daemon, drivers, ingress panel, and its tests |
| `custom_components/dashcam_sync/` | The integration (the Marketplace installs this folder) |
| `integration/` | The integration's tests and tool settings; run its checks from here |
| `e2e/`, `blueprints/`, `docs/`, `scripts/` | End-to-end suite, the notification blueprint, documentation, tooling |

## Set up

```bash
# App (Python 3.13)
python3.13 -m venv .venv-app && . .venv-app/bin/activate
pip install -e "app[dev]"
cd app && ruff check . && ruff format --check . && mypy && pytest --cov

# Integration and end-to-end suite (Python 3.14, like Home Assistant itself)
python3.14 -m venv .venv-ha && . .venv-ha/bin/activate
pip install -r integration/requirements_test.txt PyTurboJPEG av numpy
cd integration && ruff check --config pyproject.toml . ../custom_components && mypy && pytest --cov
```

ffmpeg is needed for the post-processing tests (they skip without it).

Try the app without a car: `python scripts/fake_camera.py` starts a fake camera and `scripts/dev.sh` runs the daemon against it.

Or just use the Makefile: `make setup`, then `make check` (lint, types, tests, e2e, docs), `make ui` for the browser tests and `make help` for the rest. `pip install pre-commit && pre-commit install` runs ruff, actionlint and shellcheck on every commit.

## Quality bars

- App: `ruff`, `mypy --strict`, 90 % line coverage. Integration: `ruff`, 95 % coverage.
- Every reported bug gets a fixture or a test **before** its fix merges.
- Documentation is tested: relative links, screenshots, every API route (`docs/api.md`) and every app option (`DOCS.md`) must be documented, or CI fails.
- Strings in the integration follow hassfest rules (no URLs or HTML in translations; use placeholders).
- Update `CHANGELOG.md` in the same PR. User-facing text says "app", not "add-on".

## Writing a driver

See [docs/writing-a-driver.md](docs/writing-a-driver.md). In short: capture a device profile (panel › Cameras › Capture device profile), turn it into a fixture in `app/tests/fixtures/`, write the driver against it, and CI replays every fixture against every driver to catch false positives. New drivers ship as experimental until two users confirm them on real hardware.

## Trying a branch on a real Home Assistant

In the Terminal & SSH app on Home Assistant OS:

```sh
wget -qO- https://raw.githubusercontent.com/adamstoffel/ha-dashcam-sync/<branch>/scripts/install-on-ha.sh | sh -s -- <branch>
```

It copies the app into the local apps folder (built on that machine) and the integration into `custom_components`, gives the app a new version number so the Supervisor reloads its options and translations (a `-dev` suffix would not work: pre-releases sort before the installed version), and updates it. Then restart Home Assistant and hard-refresh the panel.

## Branches and releases

- `main` is the default branch and is protected by repository rulesets (Settings › Rules): work happens on a branch, lands by pull request (squash or rebase) once every CI job is green, and history stays linear. The required checks are listed by CI job name, so if you rename a job in `.github/workflows/ci.yml`, update the ruleset too or merges will wait for a check that never runs.
- Dependabot (`.github/dependabot.yml`) opens weekly PRs for workflow actions, the app's runtime dependencies and the integration's test harness. To change the app's runtime dependencies by hand, edit `app/dashcam_sync/requirements.in` and, from that folder, run `pip-compile --allow-unsafe --generate-hashes --strip-extras --output-file=requirements.txt requirements.in`. The image installs only hash-checked packages.
- Releases are tags `vYYYY.M.patch` on `main` (betas `vYYYY.M.patchbN`). Release tags are immutable. The release workflow refuses a stable version until the hardware gate for that version passes.
- **Releases only run by hand, and take two pull requests with the Release workflow between them.** The Supervisor pulls the image of whatever version `app/dashcam_sync/config.yaml` names on `main` as soon as it sees it, so that version moves only once the images exist. In this order:
  1. **Bump the release version.** In a PR, set the new version in the integration's `manifest.json`, the app's `__init__.py` and `app/pyproject.toml`, and add its CHANGELOG entry. Leave `version` in `config.yaml` alone. Merging releases nothing.
  2. **Run the release.** Actions › **Release** › *Run workflow*, pick `main`, and optionally type the version (it must be the manifest's). The workflow checks the versions and the hardware gate, refuses a version that is already released, runs CI again, builds, signs and pushes both images, and creates the GitHub release (and with it the tag on that commit). The Marketplace has the integration from here. A beta is a regular GitHub release until the first stable release exists, and a prerelease after that: the Marketplace hides prereleases by default, and with no regular release it would offer and install the newest commit on `main` instead. If a job fails, open the run to see which one:
     - **Before *github-release*:** nothing is offered anywhere yet. Fix the cause and run the workflow again, or use *Re-run failed jobs* for a passing glitch.
     - **From *github-release* on:** the release and its tag exist and the Marketplace already has the integration, so a new run stops at "is already released". Use *Re-run failed jobs* on that run instead.
     - **Only the last job failed:** the release is out; open the store PR (step 3) by hand.
  3. **Offer it in the app store.** A second PR sets `version` in `config.yaml` to the released version. With the release bot set up (below), the Release run's last job, *Offer it in the app store*, opens that PR (`store-YYYY.M.patch`) and turns on auto-merge, so it merges by itself once CI is green: check that it did. Without the bot, or if opening it failed, the job warns and puts the exact commands in the run's summary; in short, on a branch from the newest `main`, `python scripts/check_versions.py --set-store vYYYY.M.patch`, commit, push, open the PR and merge it once CI is green. **The release is not finished until this PR is merged**: until then Home Assistant does not offer the app update, and anyone who updates the integration gets a repair saying the app is a different release.

  The checks keep the order, so neither PR can jump ahead: `python scripts/check_versions.py` refuses a `config.yaml` version ahead of the release version, and CI (*Versions agree, scripts work*) refuses one whose images are not published (`check_versions.py --store-images` lists them). The release workflow never writes to `main` and needs no ruleset bypass.

- **Release bot.** The store PR is opened with a GitHub App's token, not the workflow's `GITHUB_TOKEN`: GitHub runs no workflows on a PR that `GITHUB_TOKEN` opens, so its required checks would never pass. To set it up once:
  1. Settings › Developer settings › GitHub Apps › **New GitHub App**. Any name; the repository URL as homepage; untick Webhook *Active*. Repository permissions: **Contents** and **Pull requests**, read and write. Install it *Only on this account*.
  2. On the App's page, note its **Client ID**, and under *Private keys* generate one (a `.pem` file downloads).
  3. *Install App* › this account › *Only select repositories* › this repository.
  4. In this repository's Settings › Secrets and variables › Actions: `RELEASE_CLIENT_ID` (the Client ID; a variable or a secret) and a **secret** `RELEASE_APP_PRIVATE_KEY` (the whole `.pem` file). Then delete the downloaded file.
  5. Settings › General: tick **Allow auto-merge**.

  Each run trades the key for an installation token limited to this repository, Contents and Pull requests, which expires within the hour and is revoked when the job ends. If the ruleset ever requires an approving review, auto-merge waits for one. To replace the key, generate a new one, update the secret, and delete the old key on the App's page.
