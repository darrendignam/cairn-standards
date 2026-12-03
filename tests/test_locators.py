"""Where each source type fetches from, and what the write-once gate compares for it.

`artifact_locator` is the one place precedence is decided, so the gate and the fetch agree by
construction. That only holds if the locator carries exactly the coordinates the fetch reads:
a coordinate it carries but the fetch ignores is a false repoint, and one the fetch reads but
it misses is a repoint nobody is told about.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import FakeClient, MANIFEST, workspace

from cairn.manifest import (
    Artifact,
    Lifecycle,
    MajorLine,
    ManifestError,
    Release,
    Source,
    Standard,
    Steward,
    artifact_locator,
    compare_to_baseline,
    load_all,
)
from cairn.sync import SyncError, resolve

XSD = "{ name: demo.xsd, role: schema, from: repo, path: demo.xsd }"


def _published(tmp_path: Path, name: str, artifact: str, source_ref: str = "main", release_ref: str = "v1.0.0"):
    body = (
        MANIFEST.replace(XSD, artifact)
        .replace("ref: main }", f"ref: {source_ref} }}")
        .replace("    ref: v1.0.0\n", f"    ref: {release_ref}\n")
    )
    return load_all(workspace(tmp_path / name, {"demo": body}))


def _repoints(tmp_path: Path, before_artifact: str, after_artifact: str, **after) -> list[str]:
    before = _published(tmp_path, "before", before_artifact)
    errors = compare_to_baseline(_published(tmp_path, "after", after_artifact, **after), before)
    print(errors)
    return errors


# --- release-asset: the tag is release_tag, then the release's ref, then source.ref ----------

PDF_ASSET = "{ name: demo.pdf, role: documentation, from: release-asset, asset: demo.pdf }"
PDF_TAGGED = "{ name: demo.pdf, role: documentation, from: release-asset, asset: demo.pdf, release_tag: assets-1 }"


def test_moving_the_release_ref_repoints_an_untagged_release_asset(tmp_path):
    errors = _repoints(tmp_path, PDF_ASSET, PDF_ASSET, release_ref="v1.0.1")
    assert len(errors) == 1 and "'v1.0.0' -> 'v1.0.1'" in errors[0], errors


def test_moving_the_release_ref_does_not_repoint_a_tagged_release_asset(tmp_path):
    """The download reads release_tag first, so the release's ref never reaches it."""
    assert _repoints(tmp_path, PDF_TAGGED, PDF_TAGGED, release_ref="v1.0.1") == []


def test_changing_the_release_tag_repoints_a_release_asset(tmp_path):
    errors = _repoints(tmp_path, PDF_TAGGED, PDF_TAGGED.replace("assets-1", "assets-2"))
    assert len(errors) == 1 and "'assets-1' -> 'assets-2'" in errors[0], errors


def test_the_fetch_asks_for_the_tag_the_gate_compared(tmp_path):
    std = _published(tmp_path, "ws", PDF_TAGGED)[0]
    rel, art = std.releases[0], std.releases[0].artifacts[0]
    client = FakeClient(b"", json_body={"assets": [{"name": "demo.pdf", "browser_download_url": "https://x/demo.pdf"}]})

    resolved = resolve(std, rel, art, client)

    locator = artifact_locator(std, rel, art)
    assert locator["ref"] == "assets-1"
    assert resolved.ref == locator["ref"] and resolved.repo == locator["repo"]
    assert client.requested[-1].endswith(f"/repos/owner/repo/releases/tags/{locator['ref']}"), client.requested


# --- from: url reads nothing but its url -------------------------------------------------------

LANDING = '{ name: demo.pdf, role: documentation, from: url, url: "https://example.org/demo.pdf" }'


def test_moving_the_source_repo_does_not_repoint_a_url_artifact(tmp_path):
    before = _published(tmp_path, "before", LANDING)
    after_body = MANIFEST.replace(XSD, LANDING).replace("repo: owner/repo", "repo: owner/renamed")
    after = load_all(workspace(tmp_path / "after", {"demo": after_body}))
    assert compare_to_baseline(after, before) == []


def test_moving_the_source_ref_does_not_repoint_a_url_artifact(tmp_path):
    assert _repoints(tmp_path, LANDING, LANDING, source_ref="moved") == []


def test_changing_the_url_still_repoints(tmp_path):
    errors = _repoints(tmp_path, LANDING, LANDING.replace("demo.pdf\" }", "other.pdf\" }"))
    assert len(errors) == 1 and "other.pdf" in errors[0], errors


# --- fields a source type never reads are refused, not silently ignored ----------------------

@pytest.mark.parametrize(
    "artifact, unused",
    [
        ("{ name: a.pdf, role: documentation, from: release-asset, asset: a.pdf, ref: v9 }", "ref"),
        ("{ name: a.pdf, role: documentation, from: release-asset, asset: a.pdf, path: a.pdf }", "path"),
        ('{ name: a.pdf, role: documentation, from: url, url: "https://example.org/a.pdf", repo: o/r }', "repo"),
        ('{ name: a.pdf, role: documentation, from: url, url: "https://example.org/a.pdf", ref: v9 }', "ref"),
        ("{ name: a.xsd, role: schema, from: repo, path: a.xsd, release_tag: v9 }", "release_tag"),
        ("{ name: a.xsd, role: schema, from: repo, path: a.xsd, asset: a.xsd }", "asset"),
        ("{ name: a.pdf, role: documentation, from: github-pages, path: a.pdf, ref: gh-pages }", "ref"),
    ],
)
def test_a_field_the_source_type_ignores_is_refused(tmp_path, artifact, unused):
    with pytest.raises(ManifestError, match=f"does not use '{unused}'") as caught:
        load_all(workspace(tmp_path / "ws", {"demo": MANIFEST.replace(XSD, artifact)}))
    print(caught.value)


# --- github-pages ------------------------------------------------------------------------------

def _pages(repo: str) -> str:
    art = Artifact(name="a.pdf", role="documentation", from_="github-pages", path="docs/a.pdf")
    rel = Release(version="1.0.0", lifecycle=Lifecycle.DRAFT, artifacts=[art], ref="main")
    std = Standard(
        id="demo", title="Demo", summary="s", steward=Steward(org="x"),
        source=Source(type="github", repo=repo, ref="main"),
        major_lines=[MajorLine(major=1, latest="1.0.0")], releases=[rel],
    )
    return resolve(std, rel, art, FakeClient(b"")).url


def test_a_project_site_is_served_under_its_repo_name():
    assert _pages("owner/project") == "https://owner.github.io/project/docs/a.pdf"


@pytest.mark.parametrize("repo", ["owner/owner.github.io", "Owner/owner.GitHub.io"])
def test_a_user_or_organisation_site_is_served_from_the_root(repo):
    """GitHub serves `<owner>/<owner>.github.io` at the root of the owner's domain. Treated as
    a project site, every artifact resolved to a URL that does not exist."""
    owner = repo.split("/")[0]
    assert _pages(repo) == f"https://{owner}.github.io/docs/a.pdf"


@pytest.mark.parametrize(
    "repo, lands_on",
    [
        ("evil.example#/x", "evil.example"),
        ("evil.example?/x", "evil.example"),
        ("x@evil.example/y", "evil.example.github.io"),
        ("evil.example:443/x", None),  # not a URL at all once the owner becomes a port
    ],
)
def test_a_pages_url_that_leaves_the_owners_host_is_never_fetched(repo, lands_on):
    """The owner is the only manifest value Cairn puts into a host name, and `evil.example#/x`
    sent the fetch to evil.example while provenance recorded `from: github-pages`. Validation
    refuses such a repo; the syncer refuses the URL too, for a manifest that skipped the gate.
    Built without validation on purpose, since that is the case this guard is for."""
    with pytest.raises(SyncError) as caught:
        _pages(repo)
    print(f"{repo!r} refused with: {caught.value}")
    if lands_on:
        assert f"would be fetched from {lands_on!r}" in str(caught.value)
    else:
        assert "is not a URL Cairn can fetch" in str(caught.value)
