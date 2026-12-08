#!/usr/bin/env python3
"""Check the versions, and set the one the app store offers.

Two kinds of version live in the repository:

* **The release version**: the integration's manifest (the Marketplace refuses an
  install when it differs from the release tag), the app's ``__version__`` and its
  ``pyproject.toml``. A pull request bumps these together, and they must agree.
* **The app store version**: ``version`` in the app's ``config.yaml``. The Supervisor
  offers an update as soon as it sees a new value there on ``main``, and pulls the image
  of that version, so it moves only once the Release workflow has published the images:
  by a pull request of its own, after the release (CONTRIBUTING, "Branches and
  releases"). It may lag behind the release version, but never run ahead of it, and CI
  refuses it while any of its images (``--store-images``) is not published.

Usage:
  ``check_versions.py [tag]``   check; with a tag, the release version must equal it
  ``check_versions.py --set-store VERSION``   write the app store version (the store PR)
  ``check_versions.py --store-images``   the images the app store pulls, one per line
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "app/dashcam_sync/config.yaml"
CALVER = re.compile(r"(\d{4})\.(\d{1,2})\.(\d+)(?:b(\d+))?")
STORE_LINE = re.compile(r'^version:\s*"?([^"\s]+)"?\s*$', re.MULTILINE)
IMAGE_LINE = re.compile(r'^image:\s*"?([^"\s]+)"?\s*$', re.MULTILINE)
ARCH_BLOCK = re.compile(r"^arch:\s*\n((?:[ \t]+-[^\n]*\n?)+)", re.MULTILINE)


def collect() -> dict[str, str]:
    """The release version, from every file that carries it."""
    found = {
        "integration manifest.json": json.loads(
            (ROOT / "custom_components/dashcam_sync/manifest.json").read_text()
        )["version"],
    }
    init = (ROOT / "app/dashcam_sync/src/dashcam_sync/__init__.py").read_text()
    found["app __version__"] = re.search(r'__version__\s*=\s*"([^"]+)"', init).group(1)  # type: ignore[union-attr]
    pyproject = (ROOT / "app/pyproject.toml").read_text()
    found["app pyproject.toml"] = re.search(
        r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE
    ).group(1)  # type: ignore[union-attr]
    return found


def store_version() -> str:
    """The version the app store offers (config.yaml)."""
    return STORE_LINE.search(CONFIG.read_text()).group(1)  # type: ignore[union-attr]


def store_images() -> list[str]:
    """Every image the Supervisor pulls for the store version: one per architecture.

    Raises ``ValueError`` when config.yaml names no image template or no architecture,
    so that CI never passes having checked nothing.
    """
    text = CONFIG.read_text()
    image = IMAGE_LINE.search(text)
    if image is None or "{arch}" not in image.group(1):
        raise ValueError("app config.yaml has no `image:` line with an {arch} placeholder")
    block = ARCH_BLOCK.search(text)
    arches = re.findall(r"^\s+-\s*(\S+)\s*$", block.group(1), re.MULTILINE) if block else []
    if not arches:
        raise ValueError("app config.yaml lists no `arch:`")
    version = store_version()
    return [f"{image.group(1).replace('{arch}', arch)}:{version}" for arch in arches]


def order(version: str) -> tuple[int, int, int, int]:
    """Sort key: a beta comes before the release of the same number."""
    m = CALVER.fullmatch(version)
    if m is None:
        raise ValueError(f"{version!r} is not CalVer YYYY.M.patch")
    year, month, patch, beta = m.groups()
    return int(year), int(month), int(patch), int(beta) if beta else 1_000_000


def check(tag: str | None) -> list[str]:
    versions = collect()
    store = store_version()
    problems: list[str] = []
    for name, value in {**versions, "app config.yaml": store}.items():
        if not CALVER.fullmatch(value):
            problems.append(f"{name}: {value!r} is not CalVer YYYY.M.patch")
    if problems:
        return problems
    if len(set(versions.values())) != 1:
        problems.append(f"release versions disagree: {versions}")
        return problems
    release = next(iter(versions.values()))
    if order(store) > order(release):
        problems.append(
            f"app config.yaml offers {store}, ahead of the release version {release}: "
            "the app store must never offer a version whose images may not exist"
        )
    if tag:
        wanted = tag.removeprefix("v")
        if release != wanted:
            problems.append(f"the release version is {release}, the tag is {wanted}")
    return problems


def set_store(version: str) -> bool:
    """Make config.yaml offer ``version``. False when it already offers it or a newer one.

    Raises ``ValueError`` when ``version`` is ahead of the release version in this
    checkout: the store pull request starts from the newest ``main``, which may have
    moved back (a reverted version bump) since the release ran, and the store must never
    lead it.
    """
    order(version)  # validates
    found = collect()
    if len(set(found.values())) != 1:
        raise ValueError(f"release versions disagree: {found}")
    release = next(iter(found.values()))
    if order(version) > order(release):
        raise ValueError(
            f"{version} is ahead of the release version {release} in this checkout: "
            "the app store must never offer a version main does not carry"
        )
    if order(store_version()) >= order(version):
        return False
    text = CONFIG.read_text()
    CONFIG.write_text(STORE_LINE.sub(f'version: "{version}"', text, count=1))
    return True


def main(argv: list[str]) -> int:
    if argv[:1] == ["--set-store"] and len(argv) == 2:
        try:
            changed = set_store(argv[1].removeprefix("v"))
        except ValueError as err:
            print(f"ERROR: {err}")
            return 1
        print(f"app store version: {store_version()}" + ("" if changed else " (unchanged)"))
        return 0
    if argv == ["--store-images"]:
        try:
            print("\n".join(store_images()))
        except ValueError as err:
            print(f"ERROR: {err}")
            return 1
        return 0
    problems = check(argv[0] if argv else None)
    for problem in problems:
        print(f"ERROR: {problem}")
    if not problems:
        release = next(iter(collect().values()))
        print(f"versions OK: release {release}, app store offers {store_version()}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
