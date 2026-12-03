"""The syncer image runs unprivileged, and fresh volumes come up writable for it.

Builds the real image from deploy/Dockerfile.syncer, so the user, its home and the mount-point
ownership are the ones that ship. Needs docker and skips without it. Nothing here reaches the
network beyond the image build itself: the render runs on the baked registry with no sync.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO_ROOT / "deploy" / "Dockerfile.syncer"
WEB_DOCKERFILE = REPO_ROOT / "deploy" / "Dockerfile"
IMAGE = "cairn-syncer:image-test"


def _syncer_uid() -> str:
    found = re.search(r"useradd [^\n]*--uid (\d+)", DOCKERFILE.read_text(encoding="utf-8"))
    assert found, "deploy/Dockerfile.syncer creates no user with a fixed uid"
    return found.group(1)


def test_the_web_image_hands_the_volumes_to_the_syncer_user():
    """The web container may mount a fresh volume first, and seeds it; either way the syncer
    has to be able to write to what it finds. Static, because building the web image replicates
    every standard over the network."""
    uid = _syncer_uid()
    text = WEB_DOCKERFILE.read_text(encoding="utf-8")
    chowned = re.search(r"chown (\d+):(\d+) /usr/share/nginx/html /etc/nginx/cairn", text)
    assert chowned and chowned.groups() == (uid, uid), "web mount points are not owned by the syncer's uid"
    seeds = re.findall(r"COPY --from=builder --chown=(\d+):(\d+) \S+ (/seed[\w-]*/)", text)
    assert sorted(dest for *_, dest in seeds) == ["/seed-conf/", "/seed/"], seeds
    assert all((u, g) == (uid, uid) for u, g, _ in seeds), seeds


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check:
        assert result.returncode == 0, f"docker {' '.join(args)}\n{result.stdout}\n{result.stderr}"
    return result


def _docker_available() -> bool:
    return shutil.which("docker") is not None and subprocess.run(["docker", "info"], capture_output=True).returncode == 0


needs_docker = pytest.mark.skipif(not _docker_available(), reason="docker is required to build the image")


@pytest.fixture(scope="module")
def image():
    _docker("build", "-q", "-f", str(DOCKERFILE), "-t", IMAGE, str(REPO_ROOT))
    return IMAGE


@pytest.fixture
def volumes():
    names = [f"cairn-image-test-{part}-{uuid.uuid4().hex[:8]}" for part in ("site", "conf")]
    yield names
    for name in names:
        _docker("volume", "rm", "-f", name, check=False)


@needs_docker
def test_the_syncer_never_runs_as_root(image):
    """A `docker exec` takes the image's user too, so a manual run cannot leave root-owned
    files that the loop could not replace."""
    configured = _docker("image", "inspect", "--format", "{{.Config.User}}", image).stdout.strip()
    identity = _docker("run", "--rm", "--entrypoint", "sh", image, "-c", 'id -u; id -g; echo "$HOME"').stdout.split()
    print(f"USER {configured!r}, id {identity}")
    assert configured == "cairn"
    assert identity == [_syncer_uid(), _syncer_uid(), "/home/cairn"]


@needs_docker
def test_fresh_volumes_are_writable_and_the_render_runs(image, volumes):
    """Docker gives a new volume the ownership of the directory it is first mounted over, which
    is what makes a first deployment work with no chown at all."""
    site, conf = volumes
    rendered = _docker(
        "run", "--rm", "-v", f"{site}:/data/site", "-v", f"{conf}:/data/conf", "--entrypoint", "sh", image,
        "-c", "cd /app && cairn build && stat -c '%u %n' /data/site /data/site/index.html /data/conf/cairn-routes.conf",
        check=False,
    )
    print(rendered.stdout, rendered.stderr)
    assert rendered.returncode == 0, rendered.stderr
    owners = {line.split()[0] for line in rendered.stdout.splitlines() if line.startswith(("0 ", _syncer_uid() + " "))}
    assert owners == {_syncer_uid()}, rendered.stdout


@needs_docker
def test_a_root_owned_volume_is_reported_then_recovered(image, volumes):
    """Volumes a pre-0.3.0 syncer wrote are root's. The loop names the problem and the fix, and
    the documented chown recovers it."""
    site, conf = volumes
    mounts = ["-v", f"{site}:/data/site", "-v", f"{conf}:/data/conf"]
    _docker("run", "--rm", *mounts, "--user", "0", "--entrypoint", "sh", image,
            "-c", "chown -R 0:0 /data/site /data/conf && touch /data/site/.cairn-lock")

    refused = _docker("run", "--rm", *mounts, "-e", "SYNC_INTERVAL=3600", "--entrypoint", "sh", image,
                      "-c", "timeout 20 /usr/local/bin/sync-loop.sh 2>&1 | head -n 3", check=False)
    print(refused.stdout, refused.stderr)
    assert "VOLUME NOT WRITABLE: /data/site is owned by uid 0" in refused.stdout

    # The command docs/running-the-service.md gives, with compose's service mounts spelled out.
    _docker("run", "--rm", *mounts, "--user", "0", "--entrypoint", "chown", image,
            "-R", f"{_syncer_uid()}:{_syncer_uid()}", "/data/site", "/data/conf")
    rendered = _docker("run", "--rm", *mounts, "--entrypoint", "sh", image, "-c", "cd /app && cairn build", check=False)
    print(rendered.stdout, rendered.stderr)
    assert rendered.returncode == 0, rendered.stderr
