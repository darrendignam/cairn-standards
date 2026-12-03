"""What the document root actually holds, as distinct from what the manifests say it should.

Pages and routes are generated from the manifests, but some answers depend on the disk: whether
a publication's bytes are there to be pointed at, and whether something was published that no
manifest mentions any more. Every such question reads the records the sync writes, through this
module, so the render, the nginx routes and the build's report cannot answer it differently.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import ASSETS_DIRNAME, PROVENANCE_NAME, RULES_SEGMENT
from .manifest import Lifecycle, Publication, Standard
from .util import DecodeError, is_dated_revision, is_provenance_record_set, is_semver, read_text

# Strict, because a directory name read from disk becomes part of an nginx location pattern.
_STANDARD_ID = re.compile(r"\A[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_MAJOR_DIR = re.compile(r"\Av[0-9]+\Z")


@lru_cache(maxsize=None)
def load_record(unit_dir: Path) -> dict | None:
    """Read a publication's provenance record, or None if it cannot be used.

    The render must survive anything the sync refuses. A damaged record on one release used
    to raise out of `cairn build`, which returns non-zero, which stops the whole cycle - so
    one rotted file froze every healthy standard's pages, routes and 410s at their last
    state. The sync reports the damage and refuses that release; the site keeps rendering
    with whatever it can show, which is the checksums missing from one release's page.

    Keyed on the publication's directory rather than on the workspace root, because that is
    the path it actually opens: the root is resolved through `site_dir`, which CAIRN_SITE_DIR
    overrides, so two builds under one root but different document roots shared a cache entry.

    Memoised for the duration of one build, because several call sites want the same record:
    the page context, the namespace document, the catalog and the routes. `render_site` clears
    the cache at the start of each build, because a build runs after a sync that has just
    rewritten these files and a process-lifetime cache would serve the previous cycle's.

    The shape check is shared with the sync rather than restated. The two had already drifted
    once - the sync rejected valid JSON of the wrong shape a release before this side learned
    to - and the whole point of a shape contract is that both ends hold the same one.
    """
    path = unit_dir / PROVENANCE_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(read_text(path))
    except (json.JSONDecodeError, DecodeError, OSError):
        return None
    return data if is_provenance_record_set(data) else None


def published_on_disk(site: Path, std: Standard, publication: Publication) -> bool:
    """Whether the sync has frozen this publication's bytes into the document root.

    The manifest saying `published` is a promise; a record saying it is the bytes being there.
    The two differ for one cycle at least after a publication is merged, and for longer if its
    first sync fails.
    """
    return _was_published(site / std.id / publication.slug)


@dataclass(frozen=True)
class Removed:
    """A publication, or a whole standard, on disk that no manifest describes any more."""

    path: str
    published: bool


def _publication_dirs(standard_dir: Path) -> Iterator[tuple[str, Path]]:
    """(slug, directory) for every release and rules revision under one standard's folder.

    Only names a publication could have are yielded, so the slug is safe to put in a route.
    """
    for child in sorted(standard_dir.iterdir()):
        if not child.is_dir():
            continue
        if child.name.startswith("v") and is_semver(child.name[1:]):
            yield child.name, child
        elif _MAJOR_DIR.match(child.name) and (child / RULES_SEGMENT).is_dir():
            for revision in sorted((child / RULES_SEGMENT).iterdir()):
                if revision.is_dir() and is_dated_revision(revision.name):
                    yield f"{child.name}/{RULES_SEGMENT}/{revision.name}", revision


def _was_published(unit_dir: Path) -> bool:
    record = load_record(unit_dir)
    return record is not None and record.get("lifecycle") == Lifecycle.PUBLISHED


def removed_from_manifest(standards: list[Standard], site: Path) -> list[Removed]:
    """Everything the sync put on disk that the manifests no longer mention.

    The sync and the routes only ever walk manifest entries, and `location /` serves whatever
    is on disk, so deleting a publication's block left its files answering 200 under a year-long
    immutable cache, and deleting a whole standard took its namespace document and redirects
    with it, silently. The pull-request gate refuses either edit; this is the backstop for a
    manifest that reached main some other way.

    A folder at the top level counts only if it holds at least one publication, so a directory
    Cairn did not create is never mistaken for a removed standard.
    """
    if not site.is_dir():
        return []
    by_id = {std.id: std for std in standards}
    removed: list[Removed] = []
    for standard_dir in sorted(site.iterdir()):
        name = standard_dir.name
        if not standard_dir.is_dir() or name == ASSETS_DIRNAME or not _STANDARD_ID.match(name):
            continue
        units = list(_publication_dirs(standard_dir))
        std = by_id.get(name)
        if std is None:
            if units:
                removed.append(Removed(f"/{name}", any(_was_published(d) for _, d in units)))
            continue
        known = {publication.slug for publication in std.publications()}
        removed += [
            Removed(f"/{name}/{slug}", _was_published(unit_dir))
            for slug, unit_dir in units
            if slug not in known
        ]
    return removed
