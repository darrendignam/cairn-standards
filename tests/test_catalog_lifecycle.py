"""catalog.json and every badge say whether bytes are frozen, and a draft never reads as frozen.

Issue #43. The badge and the catalog's `status` used `maturity` whenever it was set, whatever
the lifecycle. `lifecycle: draft` with `maturity: stable` therefore read `stable` on every page
and `"status": "stable"` in catalog.json, while the routes were serving those same bytes as a
draft that still follows a branch. `status` was the only state the catalog carried, so a client
had no way to tell a frozen release from a moving one except a display word that could say the
opposite.

Three things are held closed here. The catalog states `lifecycle` and `served` for every release
and rules revision, and agrees with the routes about which of them are drafts. No page and no
catalog entry shows a draft as anything but `draft`. And `maturity` on a draft is refused by
validation, where the author is looking, rather than silently overridden on the page.
"""

from __future__ import annotations

import itertools
import json
import re

import pytest
from fakes import workspace

from cairn import BASE_URL
from cairn.config import site_dir
from cairn.manifest import (
    Artifact,
    Lifecycle,
    MajorLine,
    ManifestError,
    Release,
    RuleSet,
    Source,
    Standard,
    Steward,
    load_all,
)
from cairn.nginx import render_routes
from cairn.render import render_site

MATURITIES = (None, "alpha", "beta", "stable", "deprecated")

HEAD = """
id: demo
title: Demo
summary: A demo standard.
steward: { org: Someone }
source: { type: github, repo: owner/repo, ref: main }
major_lines: [ { major: 1, latest: 1.0.0 } ]
"""


def _state(lifecycle: str, served: bool, maturity: str | None, ref: str) -> str:
    """The lines of a release or revision block that carry its state, in manifest form."""
    lines = [f"    lifecycle: {lifecycle}"]
    if lifecycle == Lifecycle.PUBLISHED:
        lines.append(f"    ref: {ref}")
    if not served:
        lines.append("    served: false")
    if maturity:
        lines.append(f"    maturity: {maturity}")
    return "\n".join(lines) + "\n"


def _release(version: str, lifecycle: str = "published", served: bool = True, maturity: str | None = None) -> str:
    return (
        f"  - version: {version}\n"
        + _state(lifecycle, served, maturity, ref=f"v{version}")
        + "    artifacts:\n      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }\n"
    )


def _revision(revision: str, lifecycle: str = "published", served: bool = True, maturity: str | None = None) -> str:
    return (
        f'  - revision: "{revision}"\n    applies_to: 1\n'
        + _state(lifecycle, served, maturity, ref=f"RULES-{revision}")
        + "    artifacts:\n      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }\n"
    )


def _manifest(releases: list[str], revisions: list[str] | None = None) -> str:
    """A demo standard whose 1.0.0 is published and served, so the major line always has a
    valid `latest` and the units under test are free to be in any state at all."""
    body = HEAD + "releases:\n" + _release("1.0.0") + "".join(releases)
    if revisions:
        body += "rules:\n" + "".join(revisions)
    return body


def _load(tmp_path, body: str) -> Standard:
    (std,) = load_all(workspace(tmp_path / "ws", {"demo": body}))
    return std


# --- validation and the badge word, over every state a manifest can express -----------------------

STATES = list(itertools.product(Lifecycle, (True, False), MATURITIES))


def _state_id(state) -> str:
    lifecycle, served, maturity = state
    return f"{lifecycle}-{'served' if served else 'unserved'}-{maturity or 'no-maturity'}"


@pytest.mark.parametrize("unit", ["release", "rules revision"])
@pytest.mark.parametrize("state", STATES, ids=_state_id)
def test_only_a_served_draft_reads_draft_and_maturity_on_a_draft_is_refused(tmp_path, unit, state):
    """Every (lifecycle, served, maturity) the schema allows, through the real loader.

    The loader accepts a state, or refuses it for exactly one reason: `maturity` on a draft.
    For every state it accepts, the badge word is `draft` if and only if the bytes still follow
    a branch and are served. So the word never says frozen of a draft, and never says draft of
    something frozen. A published unit keeps its maturity on the badge; the fix must not have
    bought honesty for drafts by throwing that away.
    """
    lifecycle, served, maturity = state
    if unit == "release":
        body = _manifest([_release("1.1.0", lifecycle, served, maturity)])
    else:
        body = _manifest([], [_revision("2026-07", lifecycle, served, maturity)])

    if lifecycle is Lifecycle.DRAFT and maturity:
        with pytest.raises(ManifestError) as refused:
            _load(tmp_path, body)
        print(refused.value)
        slug = "v1.1.0" if unit == "release" else "v1/schematron/2026-07"
        assert f"{unit} {slug}: maturity '{maturity}' is set on a draft" in str(refused.value)
        return

    std = _load(tmp_path, body)
    publication = std.release("1.1.0") if unit == "release" else std.rule_set(1, "2026-07")
    print(f"{unit} {_state_id(state)}: badge {publication.label!r}")

    assert (publication.label == "draft") == (lifecycle is Lifecycle.DRAFT and served), publication.label
    if not served:
        assert publication.label == "withdrawn"
    elif lifecycle is Lifecycle.PUBLISHED:
        assert publication.label == (maturity or "stable")


# --- what catalog.json states -----------------------------------------------------------------------

# One of each state for each track. The two withdrawn releases (and the two withdrawn revisions)
# share the badge word and differ only in whether they were ever frozen, which the catalog had no
# way to say before it carried `lifecycle`.
EVERY_STATE = _manifest(
    [
        _release("1.1.0", "published", served=False, maturity="stable"),
        _release("1.2.0", "draft", served=False),
        _release("1.3.0", "draft"),
        _release("1.4.0", "published", maturity="beta"),
    ],
    [
        _revision("2026-07", "published", maturity="stable"),
        _revision("2026-08", "published", served=False),
        _revision("2026-09", "draft", served=False),
        _revision("2026-10", "draft"),
    ],
)

EXPECTED_STATES = {
    "1.0.0": {"lifecycle": "published", "served": True, "status": "stable"},
    "1.1.0": {"lifecycle": "published", "served": False, "status": "withdrawn"},
    "1.2.0": {"lifecycle": "draft", "served": False, "status": "withdrawn"},
    "1.3.0": {"lifecycle": "draft", "served": True, "status": "draft"},
    "1.4.0": {"lifecycle": "published", "served": True, "status": "beta"},
    "2026-07": {"lifecycle": "published", "served": True, "status": "stable"},
    "2026-08": {"lifecycle": "published", "served": False, "status": "withdrawn"},
    "2026-09": {"lifecycle": "draft", "served": False, "status": "withdrawn"},
    "2026-10": {"lifecycle": "draft", "served": True, "status": "draft"},
}


def _built(tmp_path, body: str):
    root = workspace(tmp_path / "ws", {"demo": body})
    standards = load_all(root)
    render_site(standards, root, log=lambda *a: None)
    (entry,) = json.loads((site_dir(root) / "catalog.json").read_text(encoding="utf-8"))["standards"]
    return standards, root, entry


def test_the_catalog_states_lifecycle_and_served_for_every_release_and_revision(tmp_path):
    """`status` alone cannot answer "may I cache this?" or "may I cite this?": it is the badge
    word, `withdrawn` covers both a frozen release and an abandoned draft, and before #43 it
    said `stable` for a draft. `lifecycle` and `served` answer those two questions directly, on
    both tracks, and `status` stays for the clients that already read it."""
    _, _, entry = _built(tmp_path, EVERY_STATE)
    stated = {
        unit.get("version") or unit["revision"]: {key: unit.get(key) for key in ("lifecycle", "served", "status")}
        for unit in entry["releases"] + entry["rules"]
    }
    print(json.dumps(stated, indent=2))

    assert stated == EXPECTED_STATES


_DRAFT_ROUTE = re.compile(r'location ~ "([^"]+)" \{\n    set \$cairn_mutable mutable;')


def test_the_catalog_and_the_routes_agree_on_which_publications_are_drafts(tmp_path):
    """The reproduction in #43 was the catalog saying `"status": "stable"` for 1.1.0 while the
    routes served 1.1.0 with a short cache because it was a draft. Two outputs of one build
    describing the same bytes in opposite terms.

    The routes are the behaviour: they mark a served draft so it is never cached as immutable.
    Every catalog entry has to say `draft` and served exactly where the routes do that.

    The routes are rendered from the manifests alone, as the catalog is. Given the document
    root they also short-cache a published unit whose bytes no sync has frozen yet, and this
    site was never synced, so every published unit would be marked too.
    """
    standards, _, entry = _built(tmp_path, EVERY_STATE)
    draft_routes = _DRAFT_ROUTE.findall(render_routes(standards))
    print("draft routes:", draft_routes)
    assert len(draft_routes) == 2, "expected one draft route per track; the comparison would be vacuous"

    for unit in entry["releases"] + entry["rules"]:
        path = unit["url"].removeprefix(BASE_URL) + "/"
        routed_as_draft = any(re.match(pattern, path) for pattern in draft_routes)
        print(f"{path}: routed as draft {routed_as_draft}, catalog {unit['lifecycle']}/served={unit['served']}")
        assert routed_as_draft == (unit["lifecycle"] == "draft" and unit["served"]), unit


# --- what every page shows -------------------------------------------------------------------------

_BADGE = re.compile(r'<span class="badge ([^"]*)">([^<]*)</span>')


def _badge_after(page: str, anchor: str) -> tuple[str, str]:
    """The (class, text) of the first badge after *anchor*. The class colours it and the text is
    what a reader sees; both are meant to be the same word, so both are checked."""
    match = _BADGE.search(page, page.index(anchor))
    assert match, f"no badge after {anchor!r}"
    return match.groups()


def _stable_draft() -> Standard:
    """The pair from #43, built as a model because validation now refuses it as a manifest.

    The page must not depend on that refusal: `label` is what every template and the catalog
    read, and it has to be honest about the lifecycle on its own.
    """
    xsd = Artifact(name="demo.xsd", role="schema", from_="repo", path="demo.xsd")
    sch = Artifact(name="demo.sch", role="schematron", from_="repo", path="demo.sch")
    return Standard(
        id="demo",
        title="Demo",
        summary="A demo standard.",
        steward=Steward(org="Someone"),
        source=Source(type="github", repo="owner/repo", ref="main"),
        major_lines=[MajorLine(major=1, latest="1.0.0")],
        releases=[
            Release(version="1.0.0", lifecycle=Lifecycle.PUBLISHED, ref="v1.0.0", artifacts=[xsd]),
            Release(version="1.1.0", lifecycle=Lifecycle.DRAFT, maturity="stable", artifacts=[xsd]),
        ],
        rules=[
            RuleSet(revision="2026-09", applies_to=1, lifecycle=Lifecycle.DRAFT, maturity="stable", artifacts=[sch]),
        ],
    )


def test_a_draft_reads_draft_on_every_page_and_in_the_catalog(tmp_path):
    """Release page, landing page (both tracks), rules page and namespace document, then the
    catalog. Each of them showed `stable` for these two drafts before #43."""
    root = tmp_path / "ws"
    render_site([_stable_draft()], root, log=lambda *a: None)
    site = site_dir(root)

    def page(*parts: str) -> str:
        return site.joinpath("demo", *parts).read_text(encoding="utf-8")

    landing = page("index.html")
    namespace = page("_ns", "v1.xhtml")
    rules_row = 'href="/demo/v1/schematron/2026-09">'
    shown = {
        "release page": _badge_after(page("v1.1.0", "index.html"), "<h1>"),
        "landing page, releases": _badge_after(landing, '<h3 id="v1.1.0">'),
        "landing page, rules": _badge_after(landing, rules_row),
        "rules page": _badge_after(page("v1", "schematron", "2026-09", "index.html"), "<h1>"),
        "namespace document, rules": _badge_after(namespace, rules_row),
    }
    catalog = json.loads((site / "catalog.json").read_text(encoding="utf-8"))["standards"][0]
    catalogued = {
        "release 1.1.0": next(r for r in catalog["releases"] if r["version"] == "1.1.0"),
        "revision 2026-09": next(r for r in catalog["rules"] if r["revision"] == "2026-09"),
    }
    print(json.dumps({"pages": shown, "catalog": catalogued}, indent=2))

    assert all(badge == ("draft", "draft") for badge in shown.values()), shown
    for name, unit in catalogued.items():
        assert (unit["lifecycle"], unit["served"], unit["status"]) == ("draft", True, "draft"), name
