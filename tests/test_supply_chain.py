"""What the deployment runs is pinned, and the pins agree with each other.

Each pin is a promise that a rebuild produces what was reviewed. These tests keep the promise
from eroding one convenient edit at a time: a tag-pinned action is mutable code running with the
publish job's token, and a floating image tag changes production on a restart with no commit to
show for it.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))
COMPOSE_FILES = sorted((REPO_ROOT / "deploy").glob("docker-compose*.yml"))

# A full commit SHA, then the release it was taken from, which is what Dependabot reads and
# rewrites when it proposes the next one.
_PINNED_ACTION = re.compile(r"\A[\w.-]+/[\w.-]+@[0-9a-f]{40}\Z")
_USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)(.*)$", re.M)


class _ComposeLoader(yaml.SafeLoader):
    """Compose's own YAML: `!reset` clears an inherited key in an overlay file."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: None)


def _steps_using(workflow: Path) -> list[tuple[str, str]]:
    return _USES.findall(workflow.read_text(encoding="utf-8"))


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_commit(workflow):
    used = _steps_using(workflow)
    assert used, f"{workflow.name} uses no actions, so this test is reading it wrongly"
    for action, comment in used:
        print(f"{workflow.name}: {action}{comment}")
        assert _PINNED_ACTION.match(action), f"{workflow.name}: {action} is not pinned to a commit SHA"
        assert re.fullmatch(r"\s*# v\d+\.\d+\.\d+", comment), (
            f"{workflow.name}: {action} has no `# vX.Y.Z` comment naming the release it pins"
        )


@pytest.mark.parametrize("compose", COMPOSE_FILES, ids=lambda p: p.name)
def test_no_service_floats_on_a_registry_tag(compose):
    """An image built from this checkout is pinned by the commit; one the operator names through
    a variable (CAIRN_TAG) is pinned in their .env. Anything else must carry its own version."""
    loaded = yaml.load(compose.read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}
    for name, service in (loaded.get("services") or {}).items():
        image = (service or {}).get("image", "")
        print(f"{compose.name}: {name} -> {image or '(built here)'}")
        if not image or (service or {}).get("build") or "${" in image:
            continue
        assert not image.endswith(":latest") and ":" in image.rsplit("/", 1)[-1], (
            f"{compose.name}: {name} runs {image}, which changes underneath a restart"
        )


# --- the Python dependency locks ---------------------------------------------------------------

RUNTIME_LOCK = REPO_ROOT / "requirements.lock"
DEV_LOCK = REPO_ROOT / "requirements-dev.lock"
_LOCKED = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+) \\$", re.M)


def _pins(lock: Path) -> dict[str, str]:
    return {canonicalize_name(name): version for name, version in _LOCKED.findall(lock.read_text(encoding="utf-8"))}


def _declared(*, extras: tuple[str, ...] = ()) -> list[Requirement]:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = project["project"]["dependencies"] + project["build-system"]["requires"]
    for extra in extras:
        declared += project["project"]["optional-dependencies"][extra]
    return [Requirement(text) for text in declared]


@pytest.mark.parametrize(("lock", "extras"), [(RUNTIME_LOCK, ()), (DEV_LOCK, ("dev",))], ids=["runtime", "dev"])
def test_the_lock_satisfies_every_declared_dependency(lock, extras):
    """A dependency added to pyproject.toml without relocking would fail the hashed install in
    every image build; this says so on the pull request instead, and says which."""
    pins = _pins(lock)
    assert pins, f"no pins read from {lock.name}, so this test is reading it wrongly"
    for requirement in _declared(extras=extras):
        name = canonicalize_name(requirement.name)
        print(f"{lock.name}: {requirement} -> {pins.get(name, 'MISSING')}")
        assert name in pins, f"{lock.name} has no pin for {requirement.name}; regenerate it (CONTRIBUTING.md)"
        assert requirement.specifier.contains(pins[name], prereleases=True), (
            f"{lock.name} pins {requirement.name}=={pins[name]}, outside {requirement}"
        )


def test_the_tests_run_against_what_ships():
    runtime, dev = _pins(RUNTIME_LOCK), _pins(DEV_LOCK)
    drifted = {name: (version, dev.get(name)) for name, version in runtime.items() if dev.get(name) != version}
    assert not drifted, f"requirements-dev.lock disagrees with requirements.lock (runtime, dev): {drifted}"


def test_every_pin_carries_a_hash():
    for lock in (RUNTIME_LOCK, DEV_LOCK):
        entries = re.split(r"\n(?=[A-Za-z0-9])", lock.read_text(encoding="utf-8").split("\n", 1)[1])
        for entry in entries:
            if _LOCKED.match(entry):
                assert "--hash=sha256:" in entry, f"{lock.name}: {entry.splitlines()[0]} has no hash"


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.syncer"])
def test_the_images_install_only_the_lock(dockerfile):
    """`pip install .` resolves the project's dependencies afresh, which is the unpinned install
    the lock replaced; the project itself has to go in with nothing resolved beside it."""
    text = (REPO_ROOT / "deploy" / dockerfile).read_text(encoding="utf-8")
    installs = re.findall(r"pip install [^\n\\]*", text)
    print(f"{dockerfile}: {installs}")
    assert any("--require-hashes -r requirements.lock" in line for line in installs), installs
    for line in installs:
        if "-r requirements.lock" not in line:
            assert "--no-deps" in line, f"{dockerfile}: `{line}` resolves dependencies outside the lock"
    python = re.search(r"^FROM python:(\d+\.\d+)", text, re.M)
    header = re.search(r"pip-compile with Python (\d+\.\d+)", RUNTIME_LOCK.read_text(encoding="utf-8"))
    assert python and header and python.group(1) == header.group(1), (
        f"{dockerfile} runs Python {python and python.group(1)} but the lock was compiled for "
        f"{header and header.group(1)}, so a version-conditional dependency could be missing"
    )


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.syncer"])
def test_dependabot_never_moves_an_image_to_a_new_line(dockerfile):
    """It proposed Python 3.15 against a lock compiled for 3.12, and nginx's odd-numbered
    mainline against a deliberate move to the stable one, on its first run."""
    config = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    docker = next(u for u in config["updates"] if u["package-ecosystem"] == "docker")
    held = {
        rule["dependency-name"]
        for rule in docker.get("ignore", [])
        if {"version-update:semver-major", "version-update:semver-minor"} <= set(rule.get("update-types", []))
    }
    for image in re.findall(r"^FROM ([\w./-]+):", (REPO_ROOT / "deploy" / dockerfile).read_text(encoding="utf-8"), re.M):
        print(f"{dockerfile}: {image} held to its line: {image in held}")
        assert image in held, f"{dockerfile}: Dependabot would move {image} to a new minor line"
