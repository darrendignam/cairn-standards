"""What the deployment runs is pinned, and the pins agree with each other.

Each pin is a promise that a rebuild produces what was reviewed. These tests keep the promise
from eroding one convenient edit at a time: a tag-pinned action is mutable code running with the
publish job's token, and a floating image tag changes production on a restart with no commit to
show for it.

The same goes for what the containers may do once running, and for what reaches the builder.
"""

from __future__ import annotations

import posixpath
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
BASE_COMPOSE = REPO_ROOT / "deploy" / "docker-compose.yml"
OVERLAYS = [compose for compose in COMPOSE_FILES if compose != BASE_COMPOSE]

# A full commit SHA, then the release it was taken from, which is what Dependabot reads and
# rewrites when it proposes the next one.
_PINNED_ACTION = re.compile(r"\A[\w.-]+/[\w.-]+@[0-9a-f]{40}\Z")
_USES = re.compile(r"^\s*-?\s*uses:\s*(\S+)(.*)$", re.M)


class _ComposeLoader(yaml.SafeLoader):
    """Compose's own YAML: `!reset` clears an inherited key in an overlay file."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: None)


def _steps_using(workflow: Path) -> list[tuple[str, str]]:
    return _USES.findall(workflow.read_text(encoding="utf-8"))


def _services(compose: Path) -> dict[str, dict]:
    loaded = yaml.load(compose.read_text(encoding="utf-8"), Loader=_ComposeLoader) or {}
    return {name: service or {} for name, service in (loaded.get("services") or {}).items()}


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
    for name, service in _services(compose).items():
        image = service.get("image", "")
        print(f"{compose.name}: {name} -> {image or '(built here)'}")
        if not image or service.get("build") or "${" in image:
            continue
        assert not image.endswith(":latest") and ":" in image.rsplit("/", 1)[-1], (
            f"{compose.name}: {name} runs {image}, which changes underneath a restart"
        )


# --- what the containers may do ----------------------------------------------------------------

# What each service gets back after dropping every capability, and nothing more or less. Each
# was confirmed by starting the container on fresh volumes without it (reasons beside them in
# docker-compose.yml). Without CHOWN, SETUID or SETGID web serves nothing; without DAC_OVERRIDE
# it cannot seed a fresh volume, and without FOWNER that seed logs an error for every file -
# both on the one start nobody watches. Any capability more is one a compromised process keeps
# for the container's whole life.
CAPABILITIES_NEEDED = {
    "web": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"},
    "syncer": set(),
    "cloudflared": set(),
}

# The keys through which an overlay could change what a container may do.
PRIVILEGE_KEYS = {"cap_add", "cap_drop", "security_opt", "read_only", "tmpfs", "privileged", "user"}

# nginx.conf does not set nginx's temp directories: they are compiled into the nginx image, all
# under this one.
NGINX_TEMP_ROOT = "/var/cache/nginx"


@pytest.mark.parametrize("name", sorted(_services(BASE_COMPOSE)))
def test_every_service_keeps_only_the_capabilities_it_uses(name):
    """Docker's default set includes NET_RAW, MKNOD and SETFCAP, which nothing here uses.
    `no-new-privileges` keeps a setuid binary (the syncer image has su and mount) from granting
    back what was dropped."""
    service = _services(BASE_COMPOSE)[name]
    kept = set(service.get("cap_add") or [])
    print(f"{name}: cap_drop={service.get('cap_drop')} cap_add={sorted(kept)} "
          f"security_opt={service.get('security_opt')}")
    assert name in CAPABILITIES_NEEDED, f"{name} is a new service: decide which capabilities it needs"
    assert service.get("cap_drop") == ["ALL"], f"{name} keeps Docker's default capabilities"
    assert kept == CAPABILITIES_NEEDED[name], (
        f"{name} adds back {sorted(kept)}, but needs exactly {sorted(CAPABILITIES_NEEDED[name])}"
    )
    assert "no-new-privileges:true" in (service.get("security_opt") or []), (
        f"{name} lets a setuid binary regain privileges"
    )


@pytest.mark.parametrize("name", ["web", "syncer"])
def test_the_images_cairn_builds_run_read_only(name):
    """Both write only to their volumes, so a writable image layer is room for a compromised
    process to change the code the container runs, and nothing else."""
    service = _services(BASE_COMPOSE)[name]
    print(f"{name}: read_only={service.get('read_only')} tmpfs={service.get('tmpfs')}")
    assert service.get("read_only") is True, f"{name} runs on a writable image"


def test_nginx_writes_only_where_the_web_service_gives_it_memory():
    """On a read-only image, nginx refuses to start if its pid file or a temp directory lands
    anywhere else, and the pid path is set in a different file from the mounts."""
    mounts = [entry.split(":", 1)[0].rstrip("/") for entry in _services(BASE_COMPOSE)["web"].get("tmpfs") or []]
    conf = (REPO_ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    pid = re.search(r"^\s*pid\s+([^\s;]+);", conf, re.M)
    assert pid, "nginx.conf no longer sets a pid path"
    temp_paths = re.findall(r"^\s*\w+_temp_path\s+([^\s;]+)", conf, re.M) or [f"{NGINX_TEMP_ROOT}/client_temp"]
    # /var/run is a symlink to /run in the nginx alpine image, and a tmpfs is mounted on the target.
    written = [re.sub(r"\A/var/run/", "/run/", pid.group(1)), *temp_paths]
    print(f"tmpfs mounts {mounts}; nginx writes {written}")
    for path in written:
        assert any(path.startswith(f"{mount}/") for mount in mounts), (
            f"nginx writes {path}, which is on the read-only image"
        )


@pytest.mark.parametrize("compose", OVERLAYS, ids=lambda p: p.name)
def test_no_overlay_changes_what_a_container_may_do(compose):
    """Every supported deployment is the base file plus overlays. Compose lets an overlay's
    scalars win and appends its lists, so an overlay is where the settings above could be undone
    without the base file, or these tests, showing it."""
    for name, service in _services(compose).items():
        touched = sorted(PRIVILEGE_KEYS & set(service))
        print(f"{compose.name}: {name} sets {touched or 'none of them'}")
        assert not touched, f"{compose.name}: {name} sets {touched}; set them in docker-compose.yml"


# --- the build context -------------------------------------------------------------------------

DOCKERIGNORE = REPO_ROOT / ".dockerignore"


def _ignore_rules() -> list[tuple[bool, re.Pattern]]:
    """.dockerignore as Docker reads it: each pattern cleaned, `**` spanning directories, `*`
    and `?` stopping at a slash, and `!` re-including. Character classes are not translated,
    because the file uses none."""
    rules = []
    for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = posixpath.normpath(line.removeprefix("!").strip()).lstrip("/")
        translated = re.sub(
            r"\*\*/|\*\*|\*|\?|[^*?]+",
            lambda m: {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(m.group(0))
            or re.escape(m.group(0)),
            pattern,
        )
        rules.append((negated, re.compile(translated + r"\Z")))
    return rules


def _excluded_from_context(path: str) -> bool:
    """The last rule matching the path, or any directory above it, decides."""
    parts = path.split("/")
    candidates = ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]
    excluded = False
    for negated, rule in _ignore_rules():
        if any(rule.match(candidate) for candidate in candidates):
            excluded = not negated
    return excluded


@pytest.mark.parametrize(
    "path",
    [".env", "deploy/.env", "deploy/.env.production", ".claude/settings.local.json",
     ".claude/worktrees/other/deploy/.env"],
)
def test_secrets_stay_out_of_the_build_context(path):
    """deploy/.env holds the tunnel and GitHub tokens. No image copies it, but the whole build
    context is sent to the builder, which may be remote."""
    excluded = _excluded_from_context(path)
    print(f"{path}: {'excluded' if excluded else 'SENT TO THE BUILDER'}")
    assert excluded, f"{path} is sent to the builder with every image build"


@pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.syncer"])
def test_the_build_context_still_holds_everything_the_images_copy(dockerfile):
    """A rule broad enough to catch every secret can catch a file a COPY needs: the build fails,
    or, for a directory, the image quietly ships without part of it."""
    assert _excluded_from_context("tests/test_cli.py"), "the matcher misreads .dockerignore"
    copies = re.findall(r"^COPY (?!--from=)(.+)$", (REPO_ROOT / "deploy" / dockerfile).read_text(encoding="utf-8"), re.M)
    sources = [source for line in copies for source in [p for p in line.split() if not p.startswith("--")][:-1]]
    assert sources, f"no COPY read from {dockerfile}, so this test is reading it wrongly"
    for source in sources:
        root = REPO_ROOT / source
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        dropped = [str(p.relative_to(REPO_ROOT)) for p in files if _excluded_from_context(str(p.relative_to(REPO_ROOT)))]
        print(f"{dockerfile}: COPY {source} ({len(files)} file(s), {len(dropped)} excluded)")
        assert files, f"{dockerfile} copies {source}, which does not exist"
        assert not dropped, f"{dockerfile} copies {source}, but .dockerignore drops {dropped}"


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
