"""Manifest fields that reach a page, a link or a fetch, and what they are not allowed to carry.

A manifest arrives as a pull request from anyone, and every field below ends up in rendered
HTML or in a URL Cairn fetches. Review should catch a hostile value, but these checks make the
safe outcome structural: a refused manifest rather than a reviewer's attention.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fakes import MANIFEST, workspace

from cairn.config import site_dir
from cairn.manifest import ManifestError, load_all
from cairn.render import render_site
from cairn.util import is_safe_artifact_name

BAD_SCHEMES = [
    "javascript:alert(document.domain)",
    "JavaScript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "file:///etc/passwd",
    "ftp://example.org/a.xsd",
    "//example.org/protocol-relative",
    "example.org/no-scheme",
    "https://exa mple.org/space",
]

GOOD_URLS = ["https://example.org/a", "http://example.org/a?b=c#d"]


def _with_links(url: str) -> str:
    return MANIFEST.replace(
        "steward: { org: Someone }",
        f'steward: {{ org: Someone }}\nlinks:\n  - {{ label: Spec, url: "{url}" }}',
    )


def _with_homepage(url: str) -> str:
    return MANIFEST.replace("steward: { org: Someone }", f'steward: {{ org: Someone, homepage: "{url}" }}')


def _with_steward_github(url: str) -> str:
    return MANIFEST.replace("steward: { org: Someone }", f'steward: {{ org: Someone, github: "{url}" }}')


def _with_artifact_url(url: str) -> str:
    return MANIFEST.replace(
        "{ name: demo.xsd, role: schema, from: repo, path: demo.xsd }",
        f'{{ name: demo.xsd, role: schema, from: url, url: "{url}" }}',
    )


PLACES = {
    "links[].url": _with_links,
    "steward.homepage": _with_homepage,
    "steward.github": _with_steward_github,
    "artifacts[].url": _with_artifact_url,
}


def _load(tmp_path: Path, body: str):
    root = workspace(tmp_path / "ws", {"demo": body})
    return load_all(root), root


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("url", BAD_SCHEMES)
def test_a_url_that_is_not_http_or_https_is_refused(tmp_path, place, url):
    body = PLACES[place](url)
    assert url in body, f"fixture did not substitute {place}"
    with pytest.raises(ManifestError, match="schema validation failed") as caught:
        _load(tmp_path, body)
    print(f"{place} = {url!r} refused with:\n{caught.value}")


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("url", BAD_SCHEMES)
def test_a_url_that_is_not_http_or_https_is_refused_by_the_code_too(tmp_path, place, url):
    """The schema is the pull request's own on a pull request, and the base branch's Cairn read
    it from there, so a pull request could delete `web_url` and link `javascript:` from a page in
    the same change. The scheme is enforced in code as well; the schema here enforces nothing."""
    root = workspace(tmp_path / "ws", {"demo": PLACES[place](url)})
    (root / "schemas" / "standard.schema.json").write_text('{"type": "object"}', encoding="utf-8")
    with pytest.raises(ManifestError, match="is not an absolute http:// or https:// URL") as caught:
        load_all(root)
    print(f"{place} = {url!r} refused with:\n{caught.value}")


@pytest.mark.parametrize("place", PLACES)
def test_a_url_with_a_trailing_newline_is_refused(tmp_path, place):
    """The schema's `$` matches before a final newline, so its http(s) pattern accepted one."""
    body = PLACES[place]("https://example.org/a\\n")
    with pytest.raises(ManifestError, match="is not an absolute http:// or https:// URL") as caught:
        _load(tmp_path, body)
    print(f"{place} refused with:\n{caught.value}")


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("url", GOOD_URLS)
def test_http_and_https_urls_are_accepted(tmp_path, place, url):
    standards, _ = _load(tmp_path, PLACES[place](url))
    assert [s.id for s in standards] == ["demo"]


@pytest.mark.parametrize("released", ["not a date", "2026-13-01", "31/07/2026", "2026-07-31T00:00:00"])
def test_released_must_be_a_calendar_date(tmp_path, released):
    body = MANIFEST.replace("ref: v1.0.0", f'ref: v1.0.0\n    released: "{released}"')
    assert released in body
    with pytest.raises(ManifestError, match="schema validation failed") as caught:
        _load(tmp_path, body)
    print(f"released = {released!r} refused with:\n{caught.value}")


def test_a_real_release_date_is_accepted(tmp_path):
    standards, _ = _load(tmp_path, MANIFEST.replace("ref: v1.0.0", 'ref: v1.0.0\n    released: "2026-07-31"'))
    assert standards[0].releases[0].released == "2026-07-31"


def test_the_summary_is_escaped_when_there_is_no_overview(tmp_path):
    hostile = "<img src=x onerror=alert(1)> & <b>bold</b>"
    standards, root = _load(tmp_path, MANIFEST.replace("summary: A demo standard.", f'summary: "{hostile}"'))
    assert standards[0].content_dir is None or not (standards[0].content_dir / "overview.md").exists()

    render_site(standards, root, log=lambda *a: None)
    page = (site_dir(root) / "demo" / "index.html").read_text()

    assert "<img src=x" not in page, "the summary reached the page as markup"
    assert "&lt;img src=x onerror=alert(1)&gt; &amp; &lt;b&gt;bold&lt;/b&gt;" in page


ARTIFACT = "{ name: demo.xsd, role: schema, from: repo, path: demo.xsd }"

TRAVERSALS = {
    "artifact path": ("path: demo.xsd }", "path: ../../evil/other/main/a.xsd }"),
    "artifact path, encoded": ("path: demo.xsd }", "path: '%2e%2e/%2E%2E/evil/a.xsd' }"),
    "artifact path, leading slash": ("path: demo.xsd }", "path: /demo.xsd }"),
    "artifact path, empty segment": ("path: demo.xsd }", "path: xml//demo.xsd }"),
    "artifact path, backslash": ("path: demo.xsd }", "path: '..\\\\evil\\\\a.xsd' }"),
    "artifact ref": ("path: demo.xsd }", "path: demo.xsd, ref: ../../evil/other/main }"),
    "artifact repo": ("path: demo.xsd }", "path: demo.xsd, repo: ../evil }"),
    "release ref": ("ref: v1.0.0", "ref: v1.0.0/../../../evil/repo/main"),
    "source ref": ("ref: main }", "ref: ./main }"),
    "source repo": ("repo: owner/repo,", "repo: ../repo,"),
}


@pytest.mark.parametrize("case", TRAVERSALS)
def test_a_locator_that_walks_out_of_its_repository_is_refused(tmp_path, case):
    old, new = TRAVERSALS[case]
    assert MANIFEST.count(old) == 1, f"fixture anchor {old!r} is not unique"
    with pytest.raises(ManifestError, match="outside the repository it names") as caught:
        _load(tmp_path, MANIFEST.replace(old, new))
    print(f"{case} refused with:\n{caught.value}")


def test_a_release_asset_tag_that_walks_out_is_refused(tmp_path):
    body = MANIFEST.replace(ARTIFACT, "{ name: demo.xsd, role: schema, from: release-asset, asset: demo.xsd, release_tag: ../../../user }")
    with pytest.raises(ManifestError, match="release_tag"):
        _load(tmp_path, body)


# Each one passes the schema's `^[^/\s]+/[^/\s]+$`, and each ends the host early once the owner is
# put into https://<owner>.github.io.
HOST_STEERING_REPOS = [
    "evil.example#/x",
    "evil.example?/x",
    "x@evil.example/y",
    "evil.example:443/x",
    "owner/repo#x",
    "ówner/repo",
    "owner/repo\n",     # the schema's `$` matches before a trailing newline
]

def _yaml_string(value: str) -> str:
    """A double-quoted YAML scalar holding *value* exactly, newline included."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


REPO_PLACES = {
    "source.repo": lambda quoted: MANIFEST.replace("repo: owner/repo,", f"repo: {quoted},"),
    "artifact repo": lambda quoted: MANIFEST.replace(
        ARTIFACT, f"{{ name: demo.pdf, role: documentation, from: github-pages, path: demo.pdf, repo: {quoted} }}"
    ),
}


@pytest.mark.parametrize("place", REPO_PLACES)
@pytest.mark.parametrize("repo", HOST_STEERING_REPOS, ids=repr)
def test_a_repo_that_could_steer_the_fetch_to_another_host_is_refused(tmp_path, place, repo):
    """`evil.example#/x` resolved to https://evil.example#.github.io/x/..., which is a request to
    evil.example, while provenance recorded `from: github-pages`. `_leaves_its_repository`
    looks for traversal and never considered the host."""
    quoted = _yaml_string(repo)
    body = REPO_PLACES[place](quoted)
    assert quoted in body, f"fixture did not substitute {place}"
    with pytest.raises(ManifestError, match="could send the fetch to another host") as caught:
        _load(tmp_path, body)
    print(f"{place} = {repo!r} refused with:\n{caught.value}")


@pytest.mark.parametrize(
    "repo", ["SAA-SDT/eas-schemas", "openpreserve/cairn-standards", "owner/owner.github.io", "a1/b_c.d-e"]
)
def test_an_ordinary_github_repo_is_accepted(tmp_path, repo):
    standards, _ = _load(tmp_path, MANIFEST.replace("repo: owner/repo,", f"repo: {repo},"))
    assert standards[0].source.repo == repo


@pytest.mark.parametrize("ref", ["main", "v1.0.0", "release/2026-07", "EAS-2026-07", "a1b2c3d"])
@pytest.mark.parametrize("path", ["demo.xsd", "xml-schemas/ead/ead.xsd", ".github/x.xsd", "v1.2/demo.xsd"])
def test_ordinary_refs_and_paths_are_accepted(tmp_path, ref, path):
    body = MANIFEST.replace("ref: v1.0.0", f"ref: {ref}").replace("path: demo.xsd }", f"path: {path} }}")
    standards, _ = _load(tmp_path, body)
    assert standards[0].releases[0].artifacts[0].path == path


# --- artifact names ----------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["eac.xsd", "EAD_v4-final.rng", "_draft.sch", "schema.1.2.xsd", "-x"])
def test_a_bare_filename_is_a_safe_artifact_name(name):
    assert is_safe_artifact_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "",               # joins to the unit's directory itself
        ".hidden",        # nginx answers 404 for any dot segment, and the temp reaper globs dots
        "../escape.xsd",  # joined onto the unit's directory, then written and unlinked
        "dir/file.xsd",
        "a b.xsd",
        "eac.xsd\n",      # `$` in a pattern matches before a trailing newline; `\Z` does not
        "eacé.xsd",
    ],
    ids=repr,
)
def test_anything_else_is_refused_as_an_artifact_name(name):
    """One predicate for the manifest gate and the provenance shape check, so the two cannot
    disagree about what may be joined onto a publication's directory."""
    assert not is_safe_artifact_name(name)
