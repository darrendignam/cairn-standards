"""What the document root actually holds, as distinct from what the manifests say it should.

Pages and routes are generated from the manifests, but some answers depend on the disk: whether
a publication's bytes are there to be pointed at, for one. Every such question reads the records
the sync writes, through this module, so the render and the nginx routes cannot answer it
differently.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .config import PROVENANCE_NAME
from .manifest import Lifecycle, Publication, Standard
from .util import DecodeError, is_provenance_record_set, read_text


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
    record = load_record(site / std.id / publication.slug)
    return record is not None and record.get("lifecycle") == Lifecycle.PUBLISHED
