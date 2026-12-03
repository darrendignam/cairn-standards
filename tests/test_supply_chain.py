"""What the deployment runs is pinned, and the pins agree with each other.

Each pin is a promise that a rebuild produces what was reviewed. These tests keep the promise
from eroding one convenient edit at a time: a tag-pinned action is mutable code running with the
publish job's token, and a floating image tag changes production on a restart with no commit to
show for it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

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
