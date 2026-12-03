"""Files and Markdown beside a manifest, and what they are not allowed to put on a page.

Prose reaches the public site from two places a pull request controls: the files under
standards/<id>/content/ and the `notes:` field of a manifest. Review should catch a hostile one,
but these checks make the safe outcome structural, as test_untrusted_manifest_fields.py does for
the manifest's URL fields.
"""

from __future__ import annotations

import os
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import markdown
import pytest
from fakes import MANIFEST, workspace

from cairn import render
from cairn.cli import EXIT_INCOMPLETE, main
from cairn.config import find_root, site_dir
from cairn.manifest import ManifestError, load_all, load_standard
from cairn.render import render_site

# --- symbolic links under standards/ (#51) -----------------------------------------------------

SECRET = "placeholder-token-for-tests"


def _secret(tmp_path: Path) -> Path:
    """A file outside the workspace holding a credential, standing in for /proc/self/environ.

    Shaped so that reading it as YAML fails, because PyYAML's error quotes the offending line:
    a manifest that is a link to it leaks the secret through the refusal message alone.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "environ"
    target.write_text(f"GITHUB_TOKEN: {SECRET}: x\n", encoding="utf-8")
    return target


def _link_overview(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "overview.md").symlink_to(secret)


def _link_release_notes(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "1.0.0.md").symlink_to(secret)


def _link_content_folder(demo: Path, secret: Path) -> None:
    (secret.parent / "overview.md").write_text(secret.read_text(encoding="utf-8"), encoding="utf-8")
    (demo / "content").symlink_to(secret.parent, target_is_directory=True)


def _link_manifest(demo: Path, secret: Path) -> None:
    (demo / "standard.yaml").unlink()
    (demo / "standard.yaml").symlink_to(secret)


def _link_standard_folder(demo: Path, secret: Path) -> None:
    elsewhere = secret.parent / "demo"
    elsewhere.mkdir()
    (elsewhere / "standard.yaml").write_text(MANIFEST, encoding="utf-8")
    (elsewhere / "content").mkdir()
    (elsewhere / "content" / "overview.md").symlink_to(secret)
    (demo / "standard.yaml").unlink()
    demo.rmdir()
    demo.symlink_to(elsewhere, target_is_directory=True)


def _link_dangling(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "overview.md").symlink_to(secret.parent / "not-there-yet")


def _link_outside_any_standard(demo: Path, secret: Path) -> None:
    (demo.parent / "README.md").symlink_to(secret)


LINKS = {
    "content/overview.md": _link_overview,
    "content/<version>.md": _link_release_notes,
    "content folder": _link_content_folder,
    "standard.yaml": _link_manifest,
    "standard folder": _link_standard_folder,
    "dangling link": _link_dangling,
    "file beside the standards": _link_outside_any_standard,
}


def _linked_workspace(tmp_path: Path, case: str) -> Path:
    root = workspace(tmp_path / "ws")
    LINKS[case](root / "standards" / "demo", _secret(tmp_path))
    return root


@pytest.mark.parametrize("case", LINKS)
def test_validate_refuses_a_symbolic_link_anywhere_under_standards(tmp_path, case):
    """Regression for #51: git and Docker's COPY keep a link as a link, and every reader of these
    files follows it, so a merged link to /proc/self/environ published the syncer's environment.
    Each case is a different place to put one; all of them must be refused, by name."""
    root = _linked_workspace(tmp_path, case)

    with pytest.raises(ManifestError, match="symbolic links are refused") as caught:
        load_all(root)

    print(f"{case} refused with:\n{caught.value}")
    assert "standards" in str(caught.value), "the refusal does not say where the link is"
    assert SECRET not in str(caught.value), "the refusal quoted what the link points at"


def test_a_linked_manifest_is_refused_before_it_is_read(tmp_path, capsys):
    """The order matters as much as the refusal. A manifest that is a link to a secret, read and
    then rejected as invalid YAML, prints the line it failed on, and the CI log of a pull request
    is public. `cairn validate` must refuse the link without ever opening it."""
    root = _linked_workspace(tmp_path, "standard.yaml")

    code = main(["validate", "--root", str(root)])

    out = capsys.readouterr()
    print(f"exit {code}\nstdout:\n{out.out}\nstderr:\n{out.err}")
    assert code == EXIT_INCOMPLETE
    assert "symbolic links are refused" in out.err
    assert SECRET not in out.out + out.err


def test_load_standard_refuses_a_link_in_its_own_folder(tmp_path):
    """load_standard is the public way to validate one folder, so it carries the same refusal as
    load_all rather than relying on its caller to have walked the tree first."""
    root = _linked_workspace(tmp_path, "content/overview.md")
    with pytest.raises(ManifestError, match="symbolic links are refused") as caught:
        load_standard(root / "standards" / "demo", root=root)
    print(caught.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list a directory whatever its mode")
def test_a_folder_the_check_cannot_list_is_refused_not_skipped(tmp_path):
    """os.walk skips a directory it cannot list unless told otherwise, and a directory nobody
    looked inside is one whose links nobody checked. That must fail, not pass by omission."""
    root = workspace(tmp_path / "ws")
    hidden = root / "standards" / "demo" / "content"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        with pytest.raises(ManifestError, match="cannot be listed") as caught:
            load_all(root)
    finally:
        hidden.chmod(0o755)
    print(caught.value)


def test_regular_files_under_standards_still_validate(tmp_path):
    root = workspace(tmp_path / "ws")
    content = root / "standards" / "demo" / "content"
    content.mkdir()
    (content / "overview.md").write_text("# Demo\n\nPlain prose.\n", encoding="utf-8")
    assert [s.id for s in load_all(root)] == ["demo"]


# The render's own refusal, for links that appear after validation ran. Each case links one
# prose file, renders, and names the page it would have reached.
RENDERED_LINKS = {
    "content/overview.md": (_link_overview, "index.html"),
    "content/<version>.md": (_link_release_notes, "v1.0.0/index.html"),
    "content folder": (_link_content_folder, "index.html"),
}


@pytest.mark.parametrize("case", RENDERED_LINKS)
def test_the_render_refuses_linked_prose_it_is_handed(tmp_path, case):
    """Regression for #51 at the point of publication: `_read_content` checked `is_file()` and
    called `read_text()`, and both follow links. The render reads prose well after validation
    and is the step that publishes it, so it refuses the link itself, falls back as it does for
    unreadable prose, and counts the page as degraded so the run reports CONTENT UNREADABLE."""
    link, page = RENDERED_LINKS[case]
    root = workspace(tmp_path / "ws")
    standards = load_all(root)
    link(root / "standards" / "demo", _secret(tmp_path))

    lines: list[str] = []
    degraded = render_site(standards, root, log=lines.append)

    html = (site_dir(root) / "demo" / page).read_text(encoding="utf-8")
    warnings = [line for line in lines if "[WARN]" in line]
    print(f"{case}: degraded={degraded}\n" + "\n".join(warnings))
    assert SECRET not in html, f"the linked file's contents reached /demo/{page}"
    assert degraded == 1
    assert len(warnings) == 1 and "refused" in warnings[0], warnings
    if page == "index.html":
        assert "<p>A demo standard.</p>" in html, "the page did not fall back to its summary"


def test_the_render_still_publishes_ordinary_prose(tmp_path):
    root = workspace(tmp_path / "ws")
    content = root / "standards" / "demo" / "content"
    content.mkdir()
    (content / "overview.md").write_text("Plain *prose* here.\n", encoding="utf-8")
    (content / "1.0.0.md").write_text("Notes for the release.\n", encoding="utf-8")

    degraded = render_site(load_all(root), root, log=lambda *a: None)

    assert degraded == 0
    assert "<em>prose</em>" in (site_dir(root) / "demo" / "index.html").read_text(encoding="utf-8")
    assert "Notes for the release." in (site_dir(root) / "demo" / "v1.0.0" / "index.html").read_text(encoding="utf-8")


# --- raw HTML, attributes and links in prose (#52) ---------------------------------------------

# Markdown that must not reach a page as anything a browser runs. Each was rendered verbatim
# before #52: Markdown passes raw HTML through, attr_list sets any attribute on any element,
# fenced_code writes attr_list's attributes into HTML of its own, and no link URL was checked.
HOSTILE = {
    "script element": "<script>alert(document.domain)</script>",
    "event handler on raw html": '<img src="x" onerror="alert(1)">',
    "svg with onload": "<svg onload=alert(1)>",
    "javascript link": "[click](javascript:alert(1))",
    "javascript link, mixed case": "[click](JaVaScRiPt:alert(1))",
    "javascript link, character reference": "[click](&#106;avascript:alert(1))",
    "javascript link, reference style": "[click][x]\n\n[x]: javascript:alert(1)",
    "javascript link, raw html": '<a href="javascript:alert(1)">click</a>',
    # Markdown expands a literal tab to spaces, which no browser strips. A character reference
    # survives Markdown and decodes to a tab, which the browser then discards from the scheme.
    "javascript link, encoded tab inside the scheme": '<a href="java&#9;script:alert(1)">click</a>',
    "javascript link, encoded newline inside the scheme": '<a href="java&#10;script:alert(1)">click</a>',
    "javascript link, leading control character": '<a href="&#1;javascript:alert(1)">click</a>',
    "javascript image": "![x](javascript:alert(1))",
    "data url": "[click](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)",
    "vbscript url": "[click](vbscript:msgbox(1))",
    "attr_list handler": '# Heading {: onclick="alert(1)" }',
    "attr_list style": 'Text that covers the page.\n{: style="position:fixed;inset:0;background:#fff" }',
    "attr_list href override": '[ok](https://example.org){: href="javascript:alert(1)" }',
    "fenced code attributes": '```{ .python onmouseover="alert(1)" style="x" }\nprint(1)\n```',
    "md_in_html": '<div markdown="1" onclick="alert(1)">*x*</div>',
    "iframe": '<iframe src="https://evil.example/"></iframe>',
    "object": '<object data="https://evil.example/x.swf"></object>',
    "form": '<form action="https://evil.example/"><input name="q"></form>',
    "base": '<base href="https://evil.example/">',
    "meta refresh": '<meta http-equiv="refresh" content="0;url=https://evil.example/">',
    "style element": "<style>.hash { display: none }</style>",
}

# Elements that load, run, submit or redirect. None belongs in prose. The page template carries
# <meta>, <link> and an inline <svg> of its own, which is why this is checked on the prose alone.
ACTIVE_TAGS = {
    "script", "iframe", "frame", "frameset", "object", "embed", "applet", "form", "input",
    "button", "textarea", "base", "meta", "link", "style", "svg", "math",
}
URL_ATTRIBUTES = {"href", "src", "action", "formaction", "data", "poster", "background", "xlink:href"}
SAFE_SCHEMES = {"", "http", "https", "mailto"}
URL_EDGES = "".join(map(chr, range(0x21)))


class _Elements(HTMLParser):
    """Every element an HTML parser builds from a page, and which of them sit inside the prose."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.everywhere: list[tuple[str, dict[str, str]]] = []
        self.prose: list[tuple[str, dict[str, str]]] = []
        self._prose_depth = 0

    def handle_starttag(self, tag, attrs):
        element = (tag, {name: value or "" for name, value in attrs})
        self.everywhere.append(element)
        if self._prose_depth:
            self.prose.append(element)
            self._prose_depth += tag == "div"
        elif tag == "div" and element[1].get("class") == "prose":
            self._prose_depth = 1

    def handle_startendtag(self, tag, attrs):
        element = (tag, {name: value or "" for name, value in attrs})
        self.everywhere.append(element)
        if self._prose_depth:
            self.prose.append(element)

    def handle_endtag(self, tag):
        if self._prose_depth and tag == "div":
            self._prose_depth -= 1


def _active_content(page: str) -> list[str]:
    """What on *page* a browser would run, load, or follow somewhere other than a web address.

    Independent of the code under test on purpose: the scheme is urllib's, read after discarding
    the tabs, newlines and edge controls a browser also discards, not the renderer's own check.
    """
    elements = _Elements()
    elements.feed(page)
    elements.close()
    found = []
    for tag, attrs in elements.everywhere:
        found += [f"{tag}[{name}]" for name in attrs if name.startswith("on") or name == "style"]
        if tag == "script":
            found.append("<script> element")
    for tag, attrs in elements.prose:
        if tag in ACTIVE_TAGS:
            found.append(f"<{tag}> element in the prose")
        for name, value in attrs.items():
            cleaned = "".join(c for c in value if c not in "\t\n\r").strip(URL_EDGES)
            if name in URL_ATTRIBUTES and urlsplit(cleaned).scheme.lower() not in SAFE_SCHEMES:
                found.append(f"{tag}[{name}={value!r}] in the prose")
    return found


def _as_notes_field(source: str) -> str:
    """The same Markdown as a release's `notes:`, the other route prose takes onto a page."""
    block = "".join(f"      {line}\n" for line in source.splitlines())
    return MANIFEST.replace("ref: v1.0.0\n", f"ref: v1.0.0\n    notes: |\n{block}")


PROSE_ROUTES = {
    "content/overview.md": "index.html",
    "content/<version>.md": "v1.0.0/index.html",
    "notes: field": "v1.0.0/index.html",
}


def _render_prose(tmp_path: Path, route: str, source: str) -> tuple[str, list[str]]:
    body = _as_notes_field(source) if route == "notes: field" else MANIFEST
    root = workspace(tmp_path / "ws", {"demo": body})
    if route != "notes: field":
        content = root / "standards" / "demo" / "content"
        content.mkdir()
        name = route.removeprefix("content/").replace("<version>", "1.0.0")
        (content / name).write_text(source, encoding="utf-8")
    lines: list[str] = []
    render_site(load_all(root), root, log=lines.append)
    return (site_dir(root) / "demo" / PROSE_ROUTES[route]).read_text(encoding="utf-8"), lines


@pytest.mark.parametrize("route", PROSE_ROUTES)
@pytest.mark.parametrize("case", HOSTILE)
def test_hostile_markdown_reaches_no_page_as_active_content(tmp_path, case, route):
    """Regression for #52: prose went to the page as Markdown rendered it, through `| safe`, on a
    site with no Content-Security-Policy. That is stored XSS on standards.openpreservation.org,
    able to rewrite the SHA-256 a release page shows. Every route prose takes, every trick."""
    page, lines = _render_prose(tmp_path, route, HOSTILE[case])

    found = _active_content(page)
    warnings = [line for line in lines if "unsafe markup neutralised" in line]
    print(f"{case} via {route}:\n  found: {found}\n  " + "\n  ".join(warnings))
    assert not found, f"{case} via {route} reached the page as {found}"
    assert warnings, "nothing was logged, so an author cannot tell why their markup vanished"


def test_a_disallowed_tag_is_shown_to_the_reader_as_text(tmp_path):
    """Shown, not silently dropped: the page itself then tells an author the tag did nothing,
    and a reviewer looking at the page sees exactly what was attempted."""
    page, _ = _render_prose(tmp_path, "content/overview.md", "Before <script>alert(1)</script> after.")
    print(page[page.index('<div class="prose">'):][:200])
    assert "Before &lt;script&gt;alert(1)&lt;/script&gt; after." in page


def test_comments_in_prose_are_dropped_not_shown(tmp_path):
    """Every overview.md in this repository opens with an HTML comment addressed to the next
    editor. Escaping raw HTML wholesale would have printed each of them on its landing page."""
    page, lines = _render_prose(tmp_path, "content/overview.md", "<!-- Provisional copy. -->\n\nThe text.\n")
    print(page[page.index('<div class="prose">'):][:200])
    assert "Provisional copy" not in page
    assert "<p>The text.</p>" in page
    assert not [line for line in lines if "unsafe markup neutralised" in line], lines


ORDINARY = """\
[TOC]

## Section {: #named .wide title="A title" }

Some *emphasis*, **strong**, `code`, an <https://example.org/auto> link, and [https](https://example.org),
[http](http://example.org), [mail](mailto:info@example.org), [relative](/ead/v4.0.0),
[sibling](../eac), [fragment](#named) and [query](?q=1) links. HTML is an abbreviation.[^note]

*[HTML]: HyperText Markup Language

![The Cairn mark](/assets/cairn-mark.svg "Cairn")

| Left | Centre | Right |
|:-----|:------:|------:|
| a    | b      | c     |

Term
:   Definition

3. three
4. four

> Quoted.

```xml
<ead xmlns="https://standards.openpreservation.org/ead/v4"/>
```

---

[^note]: A footnote.
"""


def test_ordinary_markdown_survives_the_allowlist(tmp_path):
    """The allowlist is only right if it is not also a regression: what Markdown, extra,
    sane_lists and toc produce for ordinary prose comes through, and none of it is logged."""
    page, lines = _render_prose(tmp_path, "content/overview.md", ORDINARY)
    prose = page[page.index('<div class="prose">'):]
    print(prose[:3000])

    for fragment in [
        '<div class="toc">',
        '<h2 class="wide" id="named" title="A title">Section</h2>',
        "<em>emphasis</em>", "<strong>strong</strong>", "<code>code</code>",
        '<a href="https://example.org/auto">', '<a href="https://example.org">',
        '<a href="http://example.org">', '<a href="mailto:info@example.org">',
        '<a href="/ead/v4.0.0">', '<a href="../eac">', '<a href="#named">', '<a href="?q=1">',
        '<abbr title="HyperText Markup Language">HTML</abbr>',
        '<img alt="The Cairn mark" src="/assets/cairn-mark.svg" title="Cairn" />',
        '<th align="left">Left</th>', '<th align="center">Centre</th>', '<td align="right">c</td>',
        "<dt>Term</dt>", '<ol start="3">', "<blockquote>",
        '<code class="language-xml">&lt;ead xmlns="https://standards.openpreservation.org/ead/v4"/&gt;',
        "<hr />", '<a class="footnote-ref" href="#fn:note">', '<li id="fn:note">',
    ]:
        assert fragment in prose, f"lost from ordinary prose: {fragment}"
    assert not [line for line in lines if "unsafe markup neutralised" in line], lines
    assert "style=" not in prose, "table alignment needs an inline style the CSP refuses"


class _Tokens(HTMLParser):
    """Markup as the sequence a parser reads, with comments left out and adjacent text joined."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple] = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("start", tag, tuple(sorted((name, value or "") for name, value in attrs))))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self.tokens.append(("end", tag))

    def handle_data(self, data):
        if self.tokens and self.tokens[-1][0] == "data":
            self.tokens[-1] = ("data", self.tokens[-1][1] + data)
        else:
            self.tokens.append(("data", data))


def _tokens(markup: str) -> list[tuple]:
    parser = _Tokens()
    parser.feed(markup)
    parser.close()
    return parser.tokens


LIVE_PROSE = sorted((find_root(Path(__file__).resolve().parent) / "standards").glob("*/content/*.md"))


@pytest.mark.parametrize("path", LIVE_PROSE, ids=lambda p: f"{p.parent.parent.name}/{p.name}")
def test_the_prose_this_repository_publishes_renders_as_it_did(path):
    """The fix must not change what the live site shows. Each content file here renders to the
    same elements, attributes and text as Markdown alone produced before #52, less its comments."""
    source = path.read_text(encoding="utf-8")
    lines: list[str] = []
    after = render._prose_html(source, ["extra", "sane_lists", "toc"], path.name, lines.append)
    before = markdown.markdown(source, extensions=["extra", "sane_lists", "toc"])

    print(f"{path.name}: {len(_tokens(after))} tokens; {lines}")
    assert _tokens(after) == _tokens(before)
    assert not lines


@pytest.mark.parametrize(
    "url",
    ["https://example.org", "HTTPS://EXAMPLE.ORG", "http://example.org/a?b#c", "mailto:info@example.org",
     "/ead/v4.0.0", "../eac", "relative/path", "#section", "?q=1", "//example.org/same-scheme", ""],
)
def test_web_addresses_and_relative_urls_are_safe(url):
    assert render._is_safe_url(url)


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "JAVASCRIPT:alert(1)", " javascript:alert(1)", "\x01javascript:alert(1)",
     "java\tscript:alert(1)", "java\nscript:alert(1)", "javascript\r:alert(1)", "data:text/html,x",
     "vbscript:msgbox(1)", "file:///etc/passwd", "ftp://example.org/a", "blob:https://example.org/x"],
    ids=repr,
)
def test_every_other_scheme_is_refused(url):
    """Read the way a browser reads it: tabs and newlines anywhere, and controls or spaces at
    either end, are discarded first. A check that skipped that would pass `java<TAB>script:` as
    a relative path while the browser runs it."""
    assert not render._is_safe_url(url)


@pytest.mark.parametrize(
    "markup, expected",
    [
        ("<p><em>open <a href='/x'>link", '<p><em>open <a href="/x">link</a></em></p>'),
        ("<em><strong>x</em></strong>", "<em><strong>x</strong></em>"),
        ("</div></p>text</em>", "text"),
        ("<div/>after", "<div></div>after"),
        ('<a href="/a" href="javascript:alert(1)">x</a>', '<a href="/a">x</a>'),
        ('<p title="&quot;&gt;&lt;script&gt;">x</p>', '<p title="&quot;&gt;&lt;script&gt;">x</p>'),
    ],
    ids=["unclosed", "misnested", "stray end tags", "self-closed div", "repeated attribute", "quoted value"],
)
def test_the_output_nests_and_closes_whatever_it_was_given(markup, expected):
    """Prose sits inside the page template, and an element left open in it swallows everything
    after it: the files table, the checksums. Rebuilt output closes what it opened, drops end
    tags for nothing, and keeps a repeated attribute's first value, as a browser does."""
    sanitiser = render._ProseSanitiser()
    sanitiser.feed(markup)
    result = sanitiser.result()
    print(f"{markup!r} -> {result!r}")
    assert result == expected


def test_what_was_neutralised_is_logged_by_name(tmp_path):
    _, lines = _render_prose(tmp_path, "notes: field", '[x](javascript:alert(1)) <iframe src="/x"></iframe>')
    warnings = [line for line in lines if "unsafe markup neutralised" in line]
    print("\n".join(warnings))
    assert len(warnings) == 1
    assert warnings[0].startswith("  [WARN] demo v1.0.0 notes:")
    assert "href 'javascript:alert(1)' removed from <a>" in warnings[0]
    assert "<iframe> shown as text" in warnings[0]
