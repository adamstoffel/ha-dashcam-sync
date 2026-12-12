"""Tests for the release gate scripts (run with `pytest scripts`)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

import check_ha_api as ha_api
import check_hardware_gate as gate
import check_versions as versions

ROWS = "\n".join(
    f"| Cam {d} | {d} | {a} | pass | pass | pass | pass | n/a | pass | pass |"
    for d in gate.STABLE_DRIVERS
    for a in gate.ARCHES
)
HEADER = "| camera | driver | arch | detect | list | resume | verify | remux | restore | purge |\n| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n"


def test_versions_agree_with_the_current_tag() -> None:
    current = next(iter(set(versions.collect().values())))
    assert versions.check(None) == []
    assert versions.check(f"v{current}") == []


def test_the_app_store_version_lags_but_never_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """config.yaml moves only when a release has published its images."""
    release = next(iter(set(versions.collect().values())))
    config = tmp_path / "config.yaml"
    config.write_text('name: x\nversion: "2026.1.0"\nslug: y\n')
    monkeypatch.setattr(versions, "CONFIG", config)
    assert versions.check(None) == []  # behind the release version: fine
    assert versions.check(f"v{release}") == []  # and at release time too
    assert versions.set_store(release) is True
    assert (
        'version: "' + release + '"' in config.read_text()
        and "slug: y" in config.read_text()
    )
    assert versions.set_store(release) is False  # already offered
    assert versions.set_store("2026.1.0") is False  # never moves back
    config.write_text('version: "2099.1.0"\n')
    assert any("ahead of the release version" in p for p in versions.check(None))


def test_the_store_version_never_runs_ahead_of_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The store pull request starts from the newest main, which may have moved back (the
    version bump reverted) since the release ran: --set-store stops instead of writing a
    config.yaml ahead of main's release version."""
    release = next(iter(set(versions.collect().values())))
    config = tmp_path / "config.yaml"
    config.write_text('version: "2026.1.0"\n')
    monkeypatch.setattr(versions, "CONFIG", config)
    with pytest.raises(ValueError, match=f"ahead of the release version {release}"):
        versions.set_store("2099.1.0")
    assert config.read_text() == 'version: "2026.1.0"\n'
    assert versions.main(["--set-store", "v2099.1.0"]) == 1
    assert "ERROR" in capsys.readouterr().out
    assert config.read_text() == 'version: "2026.1.0"\n'
    assert versions.main(["--set-store", f"v{release}"]) == 0  # lagging is fine
    assert f'version: "{release}"' in config.read_text()


def test_the_store_images_are_the_ones_the_supervisor_pulls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CI checks that every image the app store would pull for config.yaml's version is
    published: one per architecture, named by config.yaml's image template."""
    config = tmp_path / "config.yaml"
    config.write_text(
        'name: x\nversion: "2026.1.0b3"\nslug: y\nimage: ghcr.io/o/app-{arch}\narch:\n  - amd64\n  - aarch64\ninit: false\n'
    )
    monkeypatch.setattr(versions, "CONFIG", config)
    assert versions.store_images() == [
        "ghcr.io/o/app-amd64:2026.1.0b3",
        "ghcr.io/o/app-aarch64:2026.1.0b3",
    ]
    assert versions.main(["--store-images"]) == 0
    assert capsys.readouterr().out.split() == [
        "ghcr.io/o/app-amd64:2026.1.0b3",
        "ghcr.io/o/app-aarch64:2026.1.0b3",
    ]
    # A config.yaml the template cannot be read from is an error, not an empty list
    # (an empty list would let CI pass without checking anything).
    config.write_text('version: "2026.1.0b3"\narch:\n  - amd64\n')
    with pytest.raises(ValueError, match="image"):
        versions.store_images()
    assert versions.main(["--store-images"]) == 1
    config.write_text('version: "2026.1.0b3"\nimage: ghcr.io/o/app-{arch}\n')
    with pytest.raises(ValueError, match="arch"):
        versions.store_images()


def test_the_real_store_images() -> None:
    images = versions.store_images()
    store = versions.store_version()
    assert images == [
        f"ghcr.io/adamstoffel/dashcam-sync-app-amd64:{store}",
        f"ghcr.io/adamstoffel/dashcam-sync-app-aarch64:{store}",
    ]


def test_a_beta_sorts_before_its_release() -> None:
    assert (
        versions.order("2026.11.0b2")
        < versions.order("2026.11.0")
        < versions.order("2026.11.1b1")
    )


def test_versions_reject_a_mismatched_tag() -> None:
    problems = versions.check("v1999.1.0")
    assert problems and all("tag is 1999.1.0" in p for p in problems)


def test_gate_accepts_a_full_passing_matrix() -> None:
    assert gate.validate(HEADER + ROWS) == []


def test_gate_template_is_incomplete_by_design() -> None:
    template = (SCRIPTS.parent / "docs/hardware-gate/TEMPLATE.md").read_text()
    assert gate.validate(template)  # empty cells must not pass


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (
            lambda t: t.replace(
                "| pass | pass | pass | pass | n/a | pass | pass |",
                "| pass | fail | pass | pass | n/a | pass | pass |",
                1,
            ),
            "list = fail",
        ),
        (
            lambda t: "\n".join(t.splitlines()[:-1]),
            "no camera tested for driver http_index on aarch64",
        ),
        (
            lambda t: t.replace("novatek | amd64", "novatek | armv7"),
            "no camera tested for driver novatek on amd64",
        ),
    ],
)
def test_gate_blocks_failures_and_gaps(mutation, expected: str) -> None:  # type: ignore[no-untyped-def]
    problems = gate.validate(mutation(HEADER + ROWS))
    assert any(expected in p for p in problems), problems


def test_gate_main(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main(["x", "v2026.12.0b3"]) == 0  # betas skip the gate
    assert gate.main(["x", "v1900.1.0"]) == 1  # no results file
    assert "does not exist" in capsys.readouterr().out
    assert gate.validate("no table here") == ["no table rows found"]


# ---- the Supervisor role checker -------------------------------------------------------------

import check_supervisor_roles as roles

EXCERPT = (Path(__file__).parent / "fixtures" / "security_excerpt.py").read_text()


def test_roles_checker_accepts_the_real_rules_excerpt() -> None:
    assert roles.check(EXCERPT) == []


def test_roles_checker_notices_when_an_endpoint_is_closed_to_the_default_role() -> None:
    narrowed = EXCERPT.replace(
        'r"|/.+/info"\n            r")$"', 'r"|/host/info"\n            r")$"'
    )
    problems = roles.check(narrowed)
    assert any("GET /network/info" in p for p in problems)
    closed_discovery = EXCERPT.replace('r"|/discovery.*"\n        ', "")
    assert any("/discovery" in p for p in roles.check(closed_discovery))
    no_self = EXCERPT.replace('r"|/addons/self/(?!security|update)[^/]+"\n        ', "")
    assert any("/addons/self/options" in p for p in roles.check(no_self))


def test_roles_checker_reports_a_changed_layout_instead_of_passing() -> None:
    assert "layout changed" in roles.check("x = 1")[0]
    assert "layout changed" in roles.check("def broken(:")[0]


def test_the_endpoints_listed_are_the_ones_the_app_calls() -> None:
    src = (
        SCRIPTS.parent / "app/dashcam_sync/src/dashcam_sync/supervisor.py"
    ).read_text()
    used_in_app = set(
        re.findall(r'"/(?:network/info|discovery|addons/self/[a-z]+)', src)
    )
    listed = {path.split("/", 2)[1] for _, path in roles.USED}
    assert {"network", "discovery", "addons"} <= listed
    assert any("/network/info" in u for u in used_in_app) and any(
        "/discovery" in u for u in used_in_app
    )


# ---- CI triggers -----------------------------------------------------------------------------


def test_ci_runs_on_main_and_pull_requests() -> None:
    ci = (SCRIPTS.parent / ".github/workflows/ci.yml").read_text()
    assert "push:\n    branches: [main]" in ci and "pull_request:" in ci


def test_releases_only_run_by_hand() -> None:
    """Nothing releases on a push, a tag or a merge: only Run workflow, on main."""
    wf = SCRIPTS.parent / ".github/workflows"
    assert not (wf / "auto-release.yml").exists()
    release = (wf / "release.yml").read_text()
    triggers = release[release.index("\non:\n") : release.index("\nconcurrency:")]
    assert "workflow_dispatch:" in triggers
    for other in ("push:", "tags:", "workflow_call:", "schedule:", "pull_request"):
        assert other not in triggers, other
    for name in (p.name for p in wf.glob("*.yml")):
        if name != "release.yml":
            assert "workflows/release.yml" not in (wf / name).read_text(), name
    assert "if: github.ref != 'refs/heads/main'" in release  # a run on a branch stops
    assert "group: release\n  cancel-in-progress: false" in release
    assert (
        "is already released" in release
        and "already points at another commit" in release
    )
    assert (
        '*"HTTP 404"*) ;;' in release
    )  # only "no such release" goes on; other failures stop
    assert (
        'check_versions.py "$TAG"' in release
        and 'check_hardware_gate.py "$TAG"' in release
    )
    assert (
        "WANTED: ${{ inputs.version }}" in release
    )  # the input reaches the shell as data
    assert "${{ inputs." not in release.replace("WANTED: ${{ inputs.version }}", "")
    assert "github.ref_name" not in release
    assert "TAG: ${{ needs.gates.outputs.tag }}" in release
    assert "tag_name: ${{ env.TAG }}" in release  # the release creates the tag last
    # A release's CI is never cancelled by a later push to main.
    ci = (wf / "ci.yml").read_text()
    assert "with:\n      release: true" in release
    assert "cancel-in-progress: ${{ !inputs.release }}" in ci
    # The app store sees the new version only once its images exist: by a pull request
    # opened after the release, which CI refuses while config.yaml names an image that
    # is not published. The release itself never writes to main: the release bot (a
    # GitHub App) opens that pull request, and GITHUB_TOKEN stays read-only there.
    store = release[release.index("\n  store:\n") :]
    assert "needs: [gates, github-release]" in store and "--set-store" in store
    assert "GITHUB_STEP_SUMMARY" in store and "::warning" in store
    assert "permissions:\n      contents: read" in store
    assert "uses: actions/create-github-app-token@v3" in store
    assert (
        "RELEASE_CLIENT_ID: ${{ vars.RELEASE_CLIENT_ID || secrets.RELEASE_CLIENT_ID }}"
        in store
    )
    assert (
        "if: env.RELEASE_CLIENT_ID != ''" in store
    )  # a step's if: cannot read secrets
    assert "client-id: ${{ env.RELEASE_CLIENT_ID }}" in store
    assert "private-key: ${{ secrets.RELEASE_APP_PRIVATE_KEY }}" in store
    assert (
        "permission-contents: write\n          permission-pull-requests: write" in store
    )
    # The pull request is opened with the App's token: GitHub runs no CI on one that
    # GITHUB_TOKEN opens, so its required checks would never pass.
    assert "GH_TOKEN: ${{ steps.app-token.outputs.token }}" in store
    assert "token: ${{ steps.app-token.outputs.token || github.token }}" in store
    assert "continue-on-error: true" in store  # a broken bot falls back to the summary
    assert "steps.pr.outcome != 'success'" in store
    for gone in ("RELEASE_DEPLOY_KEY", "ssh-key", "HEAD:main"):
        assert gone not in release, gone
    metadata = ci[ci.index("\n  release-metadata:\n") :]
    assert "check_versions.py --store-images" in metadata
    assert "imagetools inspect" in metadata


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("", "v2026.12.0b1"),
        ("2026.12.0b1", "v2026.12.0b1"),
        ("v2026.12.0b1", "v2026.12.0b1"),
    ],
)
def test_the_release_tag_is_read_with_or_without_its_v(
    typed: str, expected: str
) -> None:
    """The gate's shell, run as the workflow runs it."""
    import subprocess

    release = (SCRIPTS.parent / ".github/workflows/release.yml").read_text()
    step = release[release.index("      - id: tag") :]
    script = step[
        step.index("        run: |\n") + len("        run: |\n") : step.index(
            "      - run: python"
        )
    ]
    script = "\n".join(line.removeprefix("          ") for line in script.splitlines())
    script = script.replace(
        '$(python -c \'import json;print(json.load(open("custom_components/dashcam_sync/manifest.json"))["version"])\')',
        "2026.12.0b1",
    )
    out = subprocess.run(
        ["bash", "-c", script],
        env={"WANTED": typed, "GITHUB_OUTPUT": "/dev/stdout", "GITHUB_ENV": "/dev/null", "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert f"tag={expected}" in out.splitlines()
    assert (
        f"version={expected.removeprefix('v')}" in out.splitlines()
    )  # names the release
    bad = subprocess.run(
        ["bash", "-c", script],
        env={"WANTED": "2026.12.0b1\nOTHER=1", "GITHUB_OUTPUT": "/dev/null", "GITHUB_ENV": "/dev/null", "PATH": "/usr/bin:/bin"},
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert bad.returncode == 1 and "is not a version" in bad.stdout


def _prerelease_step(
    tmp_path: Path, tag: str, released: list[str] | None
) -> subprocess.CompletedProcess[str]:
    """Run the gate that decides whether the GitHub release is a prerelease, as the
    workflow runs it, with a fake ``gh`` that lists ``released`` (None: the lookup fails)."""
    release = (SCRIPTS.parent / ".github/workflows/release.yml").read_text()
    step = release[release.index("      - id: prerelease") :]
    script = step[step.index("        run: |\n") + len("        run: |\n") :]
    script = script[: script.index("\n      - ")] if "\n      - " in script else script
    script = script[: script.index("\n\n")] if "\n\n" in script else script
    script = "\n".join(line.removeprefix("          ") for line in script.splitlines())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    if released is None:
        fake.write_text("#!/bin/sh\necho 'HTTP 502: Bad Gateway' >&2\nexit 1\n")
    else:
        fake.write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(released) + "\n")
    fake.chmod(0o755)
    out = tmp_path / "out"
    run = subprocess.run(
        ["bash", "-e", "-c", script],
        env={"TAG": tag, "GITHUB_OUTPUT": str(out), "GITHUB_REPOSITORY": "o/r", "PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    run.stdout += out.read_text() if out.exists() else ""
    return run


@pytest.mark.parametrize(
    ("tag", "released", "prerelease"),
    [
        # No stable release yet: a beta is a regular release, so the Marketplace offers and installs
        # it (it hides prereleases by default and then offers the newest commit on main).
        ("v2026.12.0b2", ["v2026.12.0b1", "v2026.11.0b2"], "false"),
        ("v2026.12.0b2", [], "false"),
        # Once a stable release exists, betas are prereleases again, so the Marketplace offers them
        # only to those who turned Pre-release on.
        ("v2027.1.0b1", ["v2026.12.0", "v2026.12.0b2"], "true"),
        ("v2027.1.0b1", ["v2026.12.0b2", "v2026.12.0"], "true"),
        # A stable release is never a prerelease.
        ("v2026.12.0", ["v2026.12.0b1"], "false"),
    ],
)
def test_a_beta_is_a_prerelease_only_once_a_stable_release_exists(
    tmp_path: Path, tag: str, released: list[str], prerelease: str
) -> None:
    run = _prerelease_step(tmp_path, tag, released)
    assert run.returncode == 0, run.stdout + run.stderr
    assert f"prerelease={prerelease}" in run.stdout.splitlines()


def test_the_prerelease_gate_stops_when_the_releases_cannot_be_listed(
    tmp_path: Path,
) -> None:
    """A failed lookup must not publish a beta as a regular release to stable users."""
    run = _prerelease_step(tmp_path, "v2027.1.0b1", None)
    assert run.returncode != 0 and "prerelease=" not in run.stdout


def test_the_github_release_takes_the_gates_answer() -> None:
    release = (SCRIPTS.parent / ".github/workflows/release.yml").read_text()
    assert (
        "prerelease: ${{ steps.prerelease.outputs.prerelease }}" in release
    )  # gates output
    assert "prerelease: ${{ needs.gates.outputs.prerelease == 'true' }}" in release
    assert "contains(env.TAG, 'b')" not in release


def test_every_release_is_named_the_same_way() -> None:
    """ "Dashcam Sync 2026.11.0b2", not the bare tag GitHub uses when no name is given."""
    release = (SCRIPTS.parent / ".github/workflows/release.yml").read_text()
    assert "version: ${{ steps.tag.outputs.version }}" in release  # gates output
    action = release[release.index("softprops/action-gh-release") :]
    action = action[: action.index("\n\n")]
    assert "name: Dashcam Sync ${{ needs.gates.outputs.version }}" in action


def _step_script(name: str) -> str:
    """The shell of the release's step called ``name``, as the workflow runs it."""
    release = (SCRIPTS.parent / ".github/workflows/release.yml").read_text()
    step = release[
        release.index(f"      - id: {name}\n")
        if f"      - id: {name}\n" in release
        else release.index(f"      - name: {name}\n") :
    ]
    script = step[step.index("        run: |\n") + len("        run: |\n") :]
    if "\n      - " in script:
        script = script[: script.index("\n      - ")]
    return "\n".join(line.removeprefix("          ") for line in script.splitlines())


def _main_checkout(tmp_path: Path, store: str) -> Path:
    """A clone of main whose config.yaml offers ``store``, with a bare ``origin``."""
    root = tmp_path / "main"
    for rel in (
        "scripts/check_versions.py",
        "app/dashcam_sync/config.yaml",
        "app/dashcam_sync/src/dashcam_sync/__init__.py",
        "app/pyproject.toml",
        "custom_components/dashcam_sync/manifest.json",
    ):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text((SCRIPTS.parent / rel).read_text())
    config = root / "app/dashcam_sync/config.yaml"
    config.write_text(
        versions.STORE_LINE.sub(f'version: "{store}"', config.read_text(), count=1)
    )
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "init.defaultBranch=main",
    ]
    subprocess.run([*git, "init", "-q"], cwd=root, check=True)
    subprocess.run([*git, "add", "."], cwd=root, check=True)
    subprocess.run([*git, "commit", "-qm", "main"], cwd=root, check=True)
    origin = tmp_path / "origin.git"
    subprocess.run([*git, "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", str(origin)], cwd=root, check=True
    )
    subprocess.run(
        ["git", "push", "-q", "origin", "HEAD:refs/heads/main"], cwd=root, check=True
    )
    return root


def _store_step(
    tmp_path: Path, store: str, tag: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the release's store job without the release bot, as the workflow runs it:
    the step that works out the change, then (if it changed something) the step that
    says how to open the pull request by hand. Returns the run and the summary."""
    root = _main_checkout(tmp_path, store)
    summary, outputs, temp = (
        tmp_path / "summary.md",
        tmp_path / "outputs",
        tmp_path / "runner-temp",
    )
    temp.mkdir()
    env = {
        "TAG": tag,
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(outputs),
        "RUNNER_TEMP": str(temp),
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
    }
    run = subprocess.run(
        ["bash", "-e", "-c", _step_script("change")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode == 0 and "changed=true" in outputs.read_text().splitlines():
        by_hand = subprocess.run(
            ["bash", "-e", "-c", _step_script("Open the app store pull request by hand")],
            cwd=root, env=env, capture_output=True, text=True, check=False,
        )  # fmt: skip
        run = subprocess.CompletedProcess(
            run.args,
            by_hand.returncode,
            run.stdout + by_hand.stdout,
            run.stderr + by_hand.stderr,
        )
    return run, summary.read_text() if summary.exists() else ""


def test_the_last_release_step_says_what_the_store_pull_request_changes(
    tmp_path: Path,
) -> None:
    """Without the release bot, the summary says how to open the pull request by hand."""
    release = next(iter(set(versions.collect().values())))
    run, summary = _store_step(tmp_path, "2026.1.0", f"v{release}")
    assert run.returncode == 0, run.stdout + run.stderr
    assert "::warning title=Not in the app store yet::" in run.stdout
    assert f"## Next step: offer {release} in the app store" in summary
    assert f"python scripts/check_versions.py --set-store v{release}" in summary
    assert f"git switch -C store-{release} origin/main" in summary
    assert f"git push --force-with-lease -u origin store-{release}" in summary
    assert '-version: "2026.1.0"' in summary and f'+version: "{release}"' in summary
    assert "@V@" not in summary


def test_the_last_release_step_is_quiet_when_main_already_offers_it(
    tmp_path: Path,
) -> None:
    release = next(iter(set(versions.collect().values())))
    run, summary = _store_step(tmp_path, release, f"v{release}")
    assert run.returncode == 0, run.stdout + run.stderr
    assert (
        "::notice::main already offers" in run.stdout and "::warning" not in run.stdout
    )
    assert "nothing more to do" in summary and "Next step" not in summary


def test_the_last_release_step_stops_when_main_no_longer_carries_the_release(
    tmp_path: Path,
) -> None:
    """main moved back (the bump was reverted) since the release ran."""
    run, summary = _store_step(tmp_path, "2026.1.0", "v2099.1.0")
    assert run.returncode == 1 and "ahead of the release version" in run.stdout
    assert summary == ""


def _bot_step(
    tmp_path: Path, *, open_pr: str = "", auto_merge: bool = True
) -> tuple[subprocess.CompletedProcess[str], str, Path, str]:
    """Run the change step, then the release bot's step, as the workflow runs them, with
    a fake ``gh`` that logs its calls. ``open_pr``: the URL of a pull request already
    open for the branch (a re-run). Returns the run, the summary, the checkout, the log."""
    release = next(iter(set(versions.collect().values())))
    root = _main_checkout(tmp_path, "2026.1.0")
    bin_dir, log = tmp_path / "bin", tmp_path / "gh.log"
    bin_dir.mkdir()
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        'case "$1 $2" in\n'
        '  "api users/"*) echo 4242 ;;\n'
        f"  \"pr list\") cat <<'JSON'\n{open_pr or '[]'}\nJSON\n ;;\n"
        '  "pr create") echo https://github.com/o/r/pull/7 ;;\n'
        f'  "pr merge") exit {0 if auto_merge else 1} ;;\n'
        "esac\n"
    )
    fake.chmod(0o755)
    summary, outputs, temp = (
        tmp_path / "summary.md",
        tmp_path / "outputs",
        tmp_path / "runner-temp",
    )
    temp.mkdir()
    env = {
        "TAG": f"v{release}",
        "BOT": "dashcam-sync-release",
        "GH_TOKEN": "fake",
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_OUTPUT": str(outputs),
        "RUNNER_TEMP": str(temp),
        "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
    }
    change = subprocess.run(
        ["bash", "-e", "-c", _step_script("change")], cwd=root, env=env, check=True
    )
    assert change.returncode == 0 and "changed=true" in outputs.read_text().splitlines()
    run = subprocess.run(
        ["bash", "-e", "-c", _step_script("pr")],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return (
        run,
        summary.read_text() if summary.exists() else "",
        root,
        log.read_text() if log.exists() else "",
    )


def test_the_release_bot_opens_the_store_pull_request_and_turns_on_auto_merge(
    tmp_path: Path,
) -> None:
    release = next(iter(set(versions.collect().values())))
    run, summary, _, log = _bot_step(tmp_path)
    assert run.returncode == 0, run.stdout + run.stderr
    # The branch holds exactly the config.yaml change, committed as the App's bot user.
    origin = tmp_path / "origin.git"
    show = subprocess.run(
        ["git", "--git-dir", str(origin), "show", "--format=%an <%ae>%n%s", f"store-{release}"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert (
        "dashcam-sync-release[bot] <4242+dashcam-sync-release[bot]@users.noreply.github.com>"
        in show
    )
    assert f"Offer {release} in the app store" in show
    assert f'+version: "{release}"' in show and "app/dashcam_sync/config.yaml" in show
    changed = subprocess.run(
        ["git", "--git-dir", str(origin), "diff", "--name-only", "main", f"store-{release}"],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    assert changed == ["app/dashcam_sync/config.yaml"]
    # main itself is never written.
    assert "HEAD:main" not in _step_script(
        "pr"
    ) and "refs/heads/main" not in _step_script("pr")
    calls = log.splitlines()
    assert any(
        c.startswith(f"pr create --base main --head store-{release}") for c in calls
    )
    assert "pr merge https://github.com/o/r/pull/7 --auto --squash" in calls
    assert "::notice::Opened https://github.com/o/r/pull/7" in run.stdout
    assert "merges by itself once CI is green" in summary


def test_a_rerun_reuses_the_open_store_pull_request(tmp_path: Path) -> None:
    run, _, _, log = _bot_step(
        tmp_path,
        open_pr='[{"url": "https://github.com/fork/r/pull/4", "isCrossRepository": true},'
        ' {"url": "https://github.com/o/r/pull/5", "isCrossRepository": false}]',
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert not any(c.startswith("pr create") for c in log.splitlines())
    assert "pr merge https://github.com/o/r/pull/5 --auto --squash" in log.splitlines()


def test_the_release_bot_never_takes_up_a_forks_pull_request(tmp_path: Path) -> None:
    """--head matches the branch name in any repository: a fork's store-<version> pull
    request must not get auto-merge; the bot opens its own instead."""
    release = next(iter(set(versions.collect().values())))
    run, _, _, log = _bot_step(
        tmp_path,
        open_pr='[{"url": "https://github.com/fork/r/pull/4", "isCrossRepository": true}]',
    )
    assert run.returncode == 0, run.stdout + run.stderr
    calls = log.splitlines()
    assert any(
        c.startswith(f"pr list --base main --head store-{release}") for c in calls
    )
    assert any(
        c.startswith(f"pr create --base main --head store-{release}") for c in calls
    )
    assert "pr merge https://github.com/o/r/pull/7 --auto --squash" in calls
    assert not any("fork/r/pull/4" in c for c in calls)


def test_the_manual_commands_work_after_the_bot_pushed_the_branch(
    tmp_path: Path,
) -> None:
    """The bot pushed store-<version>, then failed (say, opening the pull request): the
    summary's commands, run as written, must still push, not stop at non-fast-forward."""
    release = next(iter(set(versions.collect().values())))
    _, _, root, _ = _bot_step(tmp_path)
    subprocess.run(["git", "switch", "-q", "--detach", "main"], cwd=root, check=True)
    summary_tmp = tmp_path / "manual"
    summary_tmp.mkdir()
    _, summary = _store_step(summary_tmp, "2026.1.0", f"v{release}")
    block = summary[summary.index("```sh\n") + len("```sh\n") :]
    block = block[: block.index("```")]
    env = {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }  # fmt: skip
    run = subprocess.run(
        ["bash", "-e", "-c", block],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    changed = subprocess.run(
        ["git", "--git-dir", str(tmp_path / "origin.git"), "diff", "--name-only", "main", f"store-{release}"],
        capture_output=True, text=True, check=True,
    ).stdout.split()  # fmt: skip
    assert changed == ["app/dashcam_sync/config.yaml"]


def test_the_release_bot_says_so_when_auto_merge_is_off(tmp_path: Path) -> None:
    run, summary, _, _ = _bot_step(tmp_path, auto_merge=False)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "::warning title=Merge it by hand::" in run.stdout
    assert "merge it once CI is green" in summary


def _fake_ha(tmp_path: Path) -> Path:
    """A tiny stand-in for the homeassistant package, using Python 3.14's bare ``except A, B``."""
    pkg = tmp_path / "ha" / "homeassistant" / "helpers"
    pkg.mkdir(parents=True)
    (pkg.parent / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "target.py").write_text(
        "from os import path as re_exported\n"
        "class TargetSelection: ...\n"
        "def async_extract_referenced_entity_ids(): ...\n"
        "LIMIT = 3\n"
        "def risky():\n"
        "    try:\n"
        "        pass\n"
        "    except KeyError, ValueError:\n"
        "        pass\n"
    )
    (pkg / "service.py").write_text("def extract_entity_ids(): ...\n")
    (pkg / "entity_registry.py").write_text("")
    return tmp_path / "ha"


def _integration(tmp_path: Path, imports: str) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.py").write_text(imports)
    return src


def test_ha_api_check_accepts_names_that_exist(tmp_path: Path) -> None:
    src = _integration(
        tmp_path,
        "from homeassistant.helpers.target import TargetSelection, LIMIT, re_exported\n"
        "from homeassistant.helpers import entity_registry as er\n"  # a submodule
        "from homeassistant.helpers.service import extract_entity_ids\n",
    )
    assert ha_api.missing_imports(_fake_ha(tmp_path), [src]) == []


def test_ha_api_check_finds_a_name_that_was_removed(tmp_path: Path) -> None:
    src = _integration(
        tmp_path,
        "from homeassistant.helpers.service import async_extract_referenced_entity_ids\n"
        "from homeassistant.helpers.target import TargetSelection\n",
    )
    [problem] = ha_api.missing_imports(_fake_ha(tmp_path), [src])
    assert (
        "homeassistant.helpers.service has no async_extract_referenced_entity_ids"
        in problem
    )
    assert problem.endswith("mod.py:1: " + problem.split(": ", 1)[1])


def test_ha_api_check_finds_a_module_that_was_removed(tmp_path: Path) -> None:
    src = _integration(tmp_path, "from homeassistant.helpers.gone import thing\n")
    [problem] = ha_api.missing_imports(_fake_ha(tmp_path), [src])
    assert "no module homeassistant.helpers.gone" in problem


def test_ha_api_check_ignores_everything_that_is_not_homeassistant(
    tmp_path: Path,
) -> None:
    src = _integration(
        tmp_path, "from os import nothing_here\nfrom .local import x\nimport json\n"
    )
    assert ha_api.missing_imports(_fake_ha(tmp_path), [src]) == []


def test_the_minimum_ha_version_comes_from_hacs_json() -> None:
    assert re.fullmatch(r"\d{4}\.\d{1,2}\.\d+", ha_api.minimum_version())


def test_install_on_ha_copies_both_parts_and_bumps_the_version(tmp_path: Path) -> None:
    """Runs the real script with a fake wget that serves this checkout as the tarball."""
    import os
    import subprocess
    import tarfile

    root = SCRIPTS.parent
    tarball = tmp_path / "src.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        for part in ("app/dashcam_sync", "custom_components/dashcam_sync"):
            tar.add(root / part, arcname=f"ha-dashcam-sync-x/{part}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "wget").write_text(f"#!/bin/sh\ncat {tarball}\n")
    (bin_dir / "wget").chmod(0o755)
    apps, config = tmp_path / "local_apps", tmp_path / "config"
    apps.mkdir()
    config.mkdir()
    (config / "configuration.yaml").write_text("")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "DASHCAM_APPS_DIR": str(apps),
        "DASHCAM_CONFIG_DIR": str(config),
    }
    run = subprocess.run(
        ["sh", str(SCRIPTS / "install-on-ha.sh"), "some-branch"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    cfg = (apps / "dashcam_sync" / "config.yaml").read_text()
    assert "\nimage:" not in cfg
    version = re.search(r'^version: "(\d{4})\.(\d+)\.(\d{12})"$', cfg, re.MULTILINE)
    assert version, cfg[:300]
    assert (config / "custom_components" / "dashcam_sync" / "manifest.json").exists()
    assert "Check for updates" in run.stdout  # no `ha` command here: the manual steps
    assert os.access(SCRIPTS / "install-on-ha.sh", os.X_OK)

    # A second install right away (same second) must still count as newer, or the
    # Supervisor would not rebuild the changed source.
    again = subprocess.run(
        ["sh", str(SCRIPTS / "install-on-ha.sh"), "some-branch"],
        env=env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert again.returncode == 0, again.stderr
    cfg2 = (apps / "dashcam_sync" / "config.yaml").read_text()
    version2 = re.search(r'^version: "\d{4}\.\d+\.(\d{12})"$', cfg2, re.MULTILINE)
    assert version2 and int(version2[1]) > int(version[3])
    assert not list(apps.glob(".dashcam_sync.*"))  # no staging or backup left behind


def test_ha_api_check_does_not_count_names_inside_functions_or_classes(
    tmp_path: Path,
) -> None:
    ha = _fake_ha(tmp_path)
    (ha / "homeassistant" / "helpers" / "nested.py").write_text(
        "class Example:\n"
        "    def removed_helper(self): ...\n"
        "def outer():\n"
        "    local_only = 1\n"
        "try:\n"
        "    from x import guarded\n"
        "except ImportError:\n"
        "    guarded = None\n"
        "if True:\n"
        "    conditional = 1\n"
    )
    src = _integration(
        tmp_path,
        "from homeassistant.helpers.nested import Example, guarded, conditional\n"
        "from homeassistant.helpers.nested import removed_helper, local_only\n",
    )
    problems = ha_api.missing_imports(ha, [src])
    assert len(problems) == 2
    assert any("no removed_helper" in p for p in problems)
    assert any("no local_only" in p for p in problems)
