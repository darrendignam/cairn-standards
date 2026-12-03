"""The pull-request gate is part of what it guards, so its workflow is held to its own claims.

Both write-once steps run on a checkout the pull request controls. The second exists so that a
pull request cannot decide its own verdict, and that only holds while nothing the pull request
can influence reaches the code running it: not a dependency resolved fresh from PyPI.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "validate.yml"
BASE_CAIRN_STEP = "Write-once check with the base branch's Cairn"


def _steps() -> list[dict]:
    loaded = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return [step for job in loaded["jobs"].values() for step in job["steps"]]


def _step(name: str) -> dict:
    found = [step for step in _steps() if step.get("name") == name]
    assert len(found) == 1, f"validate.yml has {len(found)} steps named {name!r}; this test reads it wrongly"
    return found[0]


def _pip_installs(script: str) -> list[str]:
    return re.findall(r"pip install [^\n]*", script)


def test_every_pip_install_in_the_workflow_is_hash_locked():
    """An install that resolves dependencies itself runs whatever PyPI serves that minute. Each
    line either installs a lock with --require-hashes or installs a package with --no-deps."""
    installs = [line for step in _steps() for line in _pip_installs(step.get("run", ""))]
    print("\n".join(installs))
    assert installs, "found no pip installs in validate.yml; this test reads it wrongly"
    for line in installs:
        assert "--require-hashes -r " in line or "--no-deps" in line, (
            f"`{line}` resolves dependencies outside a lock"
        )


def test_the_base_branch_cairn_installs_only_the_base_branch_lock():
    """`pip install /tmp/baseline` resolved the base's dependencies from PyPI on every run, unlike
    every other install in the project, so the copy of the gate a pull request cannot touch ran
    on unreviewed versions. It has to be the base's lock, not the checkout's: requirements.lock in
    the working directory is the pull request's own."""
    run = _step(BASE_CAIRN_STEP)["run"]
    installs = _pip_installs(run)
    print("\n".join(installs))
    assert any("--require-hashes -r /tmp/baseline/requirements.lock" in line for line in installs), installs
    assert not any(re.search(r"-r (?!/tmp/baseline/)\S*requirements", line) for line in installs), (
        f"the base branch's Cairn installs a lock from outside the baseline checkout: {installs}"
    )
    package = [line for line in installs if line.rstrip().endswith("/tmp/baseline")]
    assert package, f"the base branch's Cairn is not installed from /tmp/baseline: {installs}"
    assert all("--no-deps" in line and "--no-build-isolation" in line for line in package), (
        f"the base package resolves or builds outside its lock: {package}"
    )


def test_the_base_branch_lock_carries_what_the_build_needs():
    """--no-build-isolation builds with what is already installed, which is only the lock. This
    checkout's lock is the one the next pull request's base install reads."""
    lock = (REPO_ROOT / "requirements.lock").read_text(encoding="utf-8")
    assert re.search(r"^setuptools==", lock, re.M), "requirements.lock has no setuptools to build cairn with"
