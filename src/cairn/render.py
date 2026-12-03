"""Render the static site: landing pages, RDDL namespace docs, catalog, sitemap, routes."""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import markdown as md
from jinja2 import Environment, PackageLoader, select_autoescape

from . import BASE_URL, __version__
from .config import ASSETS_DIRNAME, LATEST_SEGMENT, PROVENANCE_NAME, RELEASE_PAGE_NAME, RULES_SEGMENT, site_dir
from .document_root import load_record, published_on_disk
from .manifest import ManifestError, Publication, Standard
from .nginx import write_routes
from .util import DecodeError, atomic_write, reap_temp_tree, read_text

ROLE_LABELS = {
    "schema": "W3C XML Schema (XSD)",
    "relaxng": "RELAX NG",
    "nvdl": "NVDL",
    "schematron": "Schematron",
    "taglibrary-html": "Tag Library (HTML)",
    "taglibrary-pdf": "Tag Library (PDF)",
    "documentation": "Documentation",
    "license": "Licence",
    "other": "File",
}

# RDDL "natures" and "purposes" - machine-readable labels for what each resource *is*
# and why it relates to the namespace. These use http://rddl.org/ (not www., not https).
#
# NOTE (2026-07): rddl.org's TLS certificate expired around early July 2026, so https to
# that host currently fails and www.rddl.org does not resolve. We use plain http://rddl.org/.
# TODO: recheck before a future release - if they renew the cert, switch to https://rddl.org/.
RDDL_NATURE = {
    "schema": "http://www.w3.org/2001/XMLSchema",
    "relaxng": "http://relaxng.org/ns/structure/1.0",
    "nvdl": "http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0",
    "schematron": "http://purl.oclc.org/dsdl/schematron",
    "taglibrary-html": "http://www.w3.org/1999/xhtml",
    "taglibrary-pdf": "http://www.iana.org/assignments/media-types/application/pdf",
    "documentation": "http://www.w3.org/1999/xhtml",
    "license": "http://rddl.org/natures#resource",
    "other": "http://rddl.org/natures#resource",
}
RDDL_PURPOSE = {
    "schema": "http://rddl.org/purposes#normative-reference",
    "relaxng": "http://rddl.org/purposes#normative-reference",
    "nvdl": "http://rddl.org/purposes#normative-reference",
    "schematron": "http://rddl.org/purposes#normative-reference",
    "taglibrary-html": "http://rddl.org/purposes#reference",
    "taglibrary-pdf": "http://rddl.org/purposes#reference",
    "documentation": "http://rddl.org/purposes#reference",
    "license": "http://rddl.org/purposes#reference",
    "other": "http://rddl.org/purposes#reference",
}


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _env() -> Environment:
    env = Environment(
        loader=PackageLoader("cairn", "templates"),
        autoescape=select_autoescape(["html", "xhtml", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.globals.update(
        base_url=BASE_URL,
        cairn_version=__version__,
        generated_at=_now_iso(),
        role_label=role_label,
        rddl_nature=lambda r: RDDL_NATURE.get(r, RDDL_NATURE["other"]),
        rddl_purpose=lambda r: RDDL_PURPOSE.get(r, RDDL_PURPOSE["other"]),
    )
    env.filters["humansize"] = _humansize
    return env


def _humansize(n: int | None) -> str:
    if not n:
        return ""
    units = ["B", "KB", "MB", "GB"]
    size = float(n)
    for u in units:
        if size < 1024 or u == units[-1]:
            return f"{size:.0f} {u}" if u == "B" else f"{size:.1f} {u}"
        size /= 1024
    return f"{n} B"


_RAW_PREFIX = "https://raw.githubusercontent.com/"


def _github_link(source: dict | None) -> str | None:
    """Turn recorded provenance into a browsable GitHub permalink (pinned to the commit)."""
    if not source:
        return None
    url = source.get("url") or ""
    repo = source.get("repo")
    ref = source.get("commit") or source.get("ref")
    if repo and ref and url.startswith(_RAW_PREFIX):
        parts = url[len(_RAW_PREFIX):].split("/", 3)  # owner/name/ref/path...
        if len(parts) == 4:
            return f"https://github.com/{repo}/blob/{ref}/{parts[3]}"
    return url or None


def _artifact_views(std: Standard, rel: Publication, root: Path) -> list[dict]:
    prov = load_record(site_dir(root) / std.id / rel.slug)
    prov_arts = {a["name"]: a for a in prov.get("artifacts", [])} if prov else {}
    views = []
    for art in rel.artifacts:
        p = prov_arts.get(art.name, {})
        source = p.get("source") or {}
        commit = source.get("commit")
        views.append(
            {
                "name": art.name,
                "role": art.role,
                "title": art.title or role_label(art.role),
                "url": f"/{std.id}/{rel.slug}/{art.name}",
                "media_type": art.content_type(),
                "bytes": p.get("bytes"),
                "sha256": p.get("sha256"),
                "source": source,
                "github": _github_link(source),
                "upstream_repo": source.get("repo"),
                "upstream_ref": source.get("ref"),
                "commit": commit,
                "commit_short": commit[:12] if commit else None,
            }
        )
    return views


def _content_refusal(path: Path, folder: Path) -> str | None:
    """Why *path* may not be read as prose for the standard in *folder*, or None if it may.

    The folder is resolved on its own rather than through `content/`, so a `content` that is
    itself a link to somewhere else is caught as well as a link in its place.
    """
    if path.is_symlink():
        return "it is a symbolic link"
    if not path.resolve().is_relative_to(folder.resolve()):
        return f"it resolves outside {folder}"
    return None


def _read_content(std: Standard, name: str, log, degraded: list[str]) -> str | None:
    """Optional prose beside a manifest. Unreadable prose must not stop a build.

    These files are decoration: the page has a summary to fall back on. Letting a damaged one
    raise would take down the render of every other standard along with it.

    A symbolic link is refused rather than followed, and so is a path that resolves outside the
    standard's folder. `is_file()` and `read_text()` both follow links, so a committed link named
    content/overview.md published whatever it pointed at, /proc/self/environ included (#51).
    `cairn validate` refuses every link under standards/ long before this; this is the same
    refusal at the point where the bytes are read and published.
    """
    content = std.content_dir
    if content is None:
        return None
    path = content / name
    if not path.is_symlink() and not path.is_file():
        return None
    refused = _content_refusal(path, content.parent)
    if refused:
        log(f"  [WARN] {path} was refused and skipped: {refused}")
        degraded.append(str(path))
        return None
    try:
        return read_text(path)
    except (OSError, DecodeError) as exc:
        log(f"  [WARN] {path} could not be read and was skipped: {exc}")
        degraded.append(str(path))
        return None


# Prose is Markdown from a merged pull request, and it used to reach the pages exactly as
# Markdown rendered it: `<script>`, an `onerror` handler and a `javascript:` link all did (#52).
# What Markdown produces is now rebuilt from these allowlists. The tags are the ones the
# extensions in use (extra, sane_lists, toc) emit; any other tag is shown as text.
_PROSE_TAGS = frozenset({
    "a", "abbr", "blockquote", "br", "code", "dd", "div", "dl", "dt", "em", "h1", "h2", "h3",
    "h4", "h5", "h6", "hr", "img", "li", "ol", "p", "pre", "strong", "sup", "table", "tbody",
    "td", "th", "thead", "tr", "ul",
})
_VOID_TAGS = frozenset({"br", "hr", "img"})
# Attributes have to be filtered as well as tags, and no Markdown option does it: attr_list
# lets an author put any attribute on any element (`{: onclick=... }`), and fenced_code writes
# the same into HTML it assembles itself, which never passes through Markdown's element tree.
_GLOBAL_ATTRIBUTES = frozenset({"id", "class", "title"})
_TAG_ATTRIBUTES = {
    "a": frozenset({"href"}),
    "img": frozenset({"src", "alt"}),
    "ol": frozenset({"start"}),
    "td": frozenset({"align"}),
    "th": frozenset({"align"}),
}
_URL_ATTRIBUTES = frozenset({"href", "src"})
_URL_SCHEMES = frozenset({"http", "https", "mailto"})
_URL_SCHEME = re.compile(r"\A([A-Za-z][A-Za-z0-9+.-]*):")
# What a browser discards before it reads a scheme (WHATWG URL): every tab and newline, and
# leading or trailing C0 controls and spaces. Without this, `java\tscript:` is not javascript
# to the check and is to the browser.
_URL_DISCARDED = re.compile(r"[\t\n\r]")
_URL_TRIMMED = "".join(map(chr, range(0x21)))
# Tables align with the `align` attribute rather than an inline `style`, which the
# Content-Security-Policy in deploy/nginx.conf refuses and _TAG_ATTRIBUTES does not allow.
_MARKDOWN_CONFIGS = {"extra": {"tables": {"use_align_attribute": True}}}


def _is_safe_url(url: str) -> bool:
    """Whether *url* leads only to an http, https or mailto address, or is relative to the page."""
    scheme = _URL_SCHEME.match(_URL_DISCARDED.sub("", url).strip(_URL_TRIMMED))
    return scheme is None or scheme.group(1).lower() in _URL_SCHEMES


class _ProseSanitiser(HTMLParser):
    """Rebuild Markdown's HTML from the allowlists above: formatting and links, never script.

    Rebuilt rather than filtered. Every tag and attribute in the output is written here from an
    allowlist, every value and every piece of text is escaped again, so a construct this parser
    reads differently from a browser comes out as text, never as markup. A tag that is not
    allowed is shown as text, which is also what tells an author it did nothing. Comments,
    declarations and processing instructions are dropped, because HTMLParser's handlers for
    them do nothing; authors use comments for notes to each other. Elements still open at the
    end are closed, so an unclosed tag cannot swallow the page template around the prose.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._open: list[str] = []
        self.neutralised: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)
        if tag in _PROSE_TAGS and tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _PROSE_TAGS:
            self.neutralised.append(f"<{tag}> shown as text")
            self._out.append(html.escape(self.get_starttag_text() or ""))
            return
        allowed = _GLOBAL_ATTRIBUTES | _TAG_ATTRIBUTES.get(tag, frozenset())
        kept: dict[str, str] = {}
        for name, value in attrs:
            value = value or ""
            if name in kept:
                continue  # a browser keeps the first of a repeated attribute, and so does this
            if name not in allowed or (name in _URL_ATTRIBUTES and not _is_safe_url(value)):
                self.neutralised.append(f"{name} {value[:60]!r} removed from <{tag}>")
                continue
            kept[name] = value
        rendered = "".join(f' {name}="{html.escape(value)}"' for name, value in kept.items())
        if tag in _VOID_TAGS:
            self._out.append(f"<{tag}{rendered} />")
        else:
            self._out.append(f"<{tag}{rendered}>")
            self._open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in _PROSE_TAGS:
            self._out.append(html.escape(f"</{tag}>"))
            return
        # Closing an element closes everything opened inside it, so the output nests even when
        # the input does not. An end tag for nothing open is dropped.
        if tag in self._open:
            while (closed := self._open.pop()) != tag:
                self._out.append(f"</{closed}>")
            self._out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self._out.append(html.escape(data, quote=False))

    def result(self) -> str:
        self.close()
        return "".join(self._out) + "".join(f"</{tag}>" for tag in reversed(self._open))


def _prose_html(source: str, extensions: list[str], where: str, log) -> str:
    """Markdown from a pull request as HTML that can format and link, and can carry no script.

    Markdown still parses raw HTML, so comments and code blocks behave as an author expects; its
    output is what gets rebuilt. What was neutralised is logged under *where*, because a link
    that silently vanished from a page is a question nobody can answer from the page.
    """
    sanitiser = _ProseSanitiser()
    sanitiser.feed(md.markdown(source, extensions=extensions, extension_configs=_MARKDOWN_CONFIGS))
    markup = sanitiser.result()
    if sanitiser.neutralised:
        log(f"  [WARN] {where}: unsafe markup neutralised: {'; '.join(sanitiser.neutralised)}")
    return markup


def _overview_html(std: Standard, log, degraded: list[str]) -> str:
    src = _read_content(std, "overview.md", log, degraded)
    if not src:
        return f"<p>{html.escape(std.summary)}</p>"
    return _prose_html(src, ["extra", "sane_lists", "toc"], f"{std.id} overview", log)


def _notes_html(std: Standard, rel: Publication, log, degraded: list[str]) -> str | None:
    src = _read_content(std, rel.content_name, log, degraded) or rel.notes
    if not src:
        return None
    return _prose_html(src, ["extra"], f"{std.id} {rel.slug} notes", log)


def _publication_ctx(std: Standard, rel: Publication, root: Path, log, degraded: list[str]) -> dict:
    """Everything a page needs about one release or rules revision, resolved once.

    Keyed on `publication` rather than on `release`, because three templates now consume this
    and only one of them is showing releases.
    """
    return {
        "publication": rel,
        "artifacts": _artifact_views(std, rel, root),
        "notes_html": _notes_html(std, rel, log, degraded),
    }


def _write(path: Path, content: str) -> None:
    # Atomic because nginx serves this directory while the render runs, and the syncer that
    # invokes the render can be killed mid-cycle. A plain write_text can leave a truncated
    # page in the document root, which then gets served until the next successful build.
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, content.encode("utf-8"))


def _copy_assets(site: Path) -> None:
    assets_dir = site / ASSETS_DIRNAME
    assets_dir.mkdir(parents=True, exist_ok=True)
    pkg_assets = resources.files("cairn") / "assets"
    for entry in pkg_assets.iterdir():
        if entry.is_file():
            atomic_write(assets_dir / entry.name, entry.read_bytes())


def render_site(standards: list[Standard], root: Path, log=print) -> int:
    # Guarded here as well as at the CLI boundary, because this is the call that actually
    # replaces the served registry and the nginx routes with whatever it was handed.
    if not standards:
        raise ManifestError("refusing to render an empty registry: it would unpublish every URL")

    # Counted, not merely logged. A page quietly losing its overview and falling back to a
    # one-line summary is the same silence the sync's repair counters exist to end.
    degraded: list[str] = []

    # The memo below is per build, not per process: the sync immediately before this one has
    # just rewritten the records this reads.
    load_record.cache_clear()

    env = _env()
    site = site_dir(root)
    site.mkdir(parents=True, exist_ok=True)

    # The render is the last step of every cycle and the only one that looks at the whole
    # document root, so the sweep for temp files stranded by a kill belongs here. The sync
    # reaps only the release directories of plans it finished, which covers neither the pages
    # written below nor a standard that failed before its commit phase. Safe because a cycle
    # is one process doing one thing at a time; two concurrent cairn runs over one document
    # root would have larger problems than this.
    strays = reap_temp_tree(site)
    if strays:
        log(f"  [tidy] removed {strays} stranded temp file(s) under {site}")

    _copy_assets(site)

    # Root registry index
    _write(site / "index.html", env.get_template("index.html").render(standards=standards))
    log(f"  [page] /")

    for std in standards:
        def on_disk(rules: Publication, std: Standard = std) -> bool:
            return published_on_disk(site, std, rules)

        # Precompute per-release artifact views (merges manifest + provenance checksums).
        release_ctx = [_publication_ctx(std, rel, root, log, degraded) for rel in std.sorted_releases()]
        # Rules revisions per major line, so a template can show the two tracks side by side
        # without re-deriving which revision belongs where.
        rules_ctx = {
            ml.major: [
                _publication_ctx(std, rules, root, log, degraded)
                for rules in std.sorted_rules(ml.major)
            ]
            for ml in std.sorted_major_lines()
        }

        # Standard landing page
        _write(
            site / std.id / "index.html",
            env.get_template("standard.html").render(
                std=std,
                overview_html=_overview_html(std, log, degraded),
                release_ctx=release_ctx,
                rules_ctx=rules_ctx,
            ),
        )
        log(f"  [page] /{std.id}")

        # Namespace (RDDL) document per major line. A document standard has no namespace, and
        # its major-line URL redirects to the latest release instead.
        for ml in std.sorted_major_lines() if std.has_namespace else []:
            latest = std.release(ml.latest)
            if latest is None:
                continue
            _write(
                site / std.id / "_ns" / f"v{ml.major}.xhtml",
                env.get_template("namespace.xhtml").render(
                    std=std,
                    major=ml.major,
                    namespace=std.namespace_for(ml.major),
                    latest=latest,
                    artifacts=_artifact_views(std, latest, root),
                    rules_ctx=rules_ctx.get(ml.major, []),
                    current_rules=std.latest_rules(ml.major, available=on_disk),
                    rules_segment=RULES_SEGMENT,
                    latest_segment=LATEST_SEGMENT,
                ),
            )
            log(f"  [ns]   /{std.id}/v{ml.major}")

        # Concrete release landing pages
        for ctx in release_ctx:
            rel = ctx["publication"]
            _write(
                site / std.id / rel.slug / RELEASE_PAGE_NAME,
                env.get_template("release.html").render(
                    std=std, rel=rel, artifacts=ctx["artifacts"], notes_html=ctx["notes_html"]
                ),
            )

        # One page per rules revision, beside the bytes it describes
        for major, revisions in rules_ctx.items():
            # Once per major line, not once per revision: it sorts and filters the whole line,
            # and it is the same answer for every revision in it.
            current = std.latest_rules(major, available=on_disk)
            for ctx in revisions:
                rules = ctx["publication"]
                _write(
                    site / std.id / rules.slug / RELEASE_PAGE_NAME,
                    env.get_template("ruleset.html").render(
                        std=std,
                        rules=rules,
                        artifacts=ctx["artifacts"],
                        notes_html=ctx["notes_html"],
                        namespace=std.namespace_for(major),
                        tested_release=std.release(rules.tested_against) if rules.tested_against else None,
                        minimum_release=std.release(rules.minimum_version) if rules.minimum_version else None,
                        # None means no revision on this line is frozen and served, so no
                        # `latest` route exists. The page must not offer a URL that 404s.
                        current_rules=current,
                        is_current=current is rules,
                        rules_segment=RULES_SEGMENT,
                        latest_segment=LATEST_SEGMENT,
                    ),
                )
                log(f"  [page] /{std.id}/{rules.slug}")

    # Machine-readable catalog + sitemap + robots + error pages
    _write(site / "catalog.json", _render_catalog(standards, root))
    _write(site / "sitemap.xml", env.get_template("sitemap.xml").render(standards=standards))
    _write(site / "robots.txt", env.get_template("robots.txt").render())
    _write(site / "404.html", env.get_template("404.html").render())
    _write(site / "410.html", env.get_template("410.html").render())
    log("  [meta] catalog.json, sitemap.xml, robots.txt, 404, 410")

    # Generated nginx routing
    routes = write_routes(standards, root)
    log(f"  [conf] {routes}")

    return len(degraded)


def _rules_pointer(std: Standard, major: int, site: Path) -> dict:
    """The major line's moving rules pointer, or nothing at all if it has no rules.

    Absent rather than null when there are none, so a client cannot read "there is a current
    rules URL and it is null" - the key's presence is the answer to "does this line publish
    rules?". The URL it names is a redirect, never a stored document.
    """
    current = std.latest_rules(major, available=lambda rules: published_on_disk(site, std, rules))
    if current is None:
        return {}
    return {
        "rules_latest": current.revision,
        "rules_latest_url": f"{BASE_URL}/{std.id}/v{major}/{RULES_SEGMENT}/{LATEST_SEGMENT}",
    }


def _render_catalog(standards: list[Standard], root: Path) -> str:
    def artifact_json(std, rel):
        prov = load_record(site_dir(root) / std.id / rel.slug)
        prov_arts = {a["name"]: a for a in prov.get("artifacts", [])} if prov else {}
        out = []
        for art in rel.artifacts:
            p = prov_arts.get(art.name, {})
            out.append(
                {
                    "name": art.name,
                    "role": art.role,
                    "url": f"{BASE_URL}/{std.id}/{rel.slug}/{art.name}",
                    "media_type": art.content_type(),
                    "sha256": p.get("sha256"),
                    "bytes": p.get("bytes"),
                }
            )
        return out

    def state_json(unit: Publication) -> dict:
        """What a client needs to know before caching or citing a release or revision.

        `lifecycle` answers "may these bytes still change?" and `served` answers "do these
        URLs answer?", the two facts the manifest keeps apart. `status`, the badge word, was
        the only state the catalog carried: it said `stable` for a draft still following a
        branch while `maturity` was asked first, and `withdrawn` cannot say whether what was
        withdrawn had been frozen. It stays for the clients that read it.
        """
        return {"lifecycle": unit.lifecycle, "served": unit.is_served, "status": unit.label}

    def rules_json(std):
        """The rules track, ordered newest first within each major line.

        Flat rather than nested under `major_lines`, so a client asking "which rules apply to
        EAD 4?" filters on one field instead of walking two structures. `applies_to` is the
        join, and it is the same number the `.sch` file's own namespace declaration implies.
        """
        return [
            {
                "revision": rules.revision,
                "applies_to": rules.applies_to,
                "tested_against": rules.tested_against,
                "minimum_version": rules.minimum_version,
                **state_json(rules),
                "released": rules.released,
                "url": f"{BASE_URL}/{std.id}/{rules.slug}",
                "artifacts": artifact_json(std, rules),
            }
            for ml in std.sorted_major_lines()
            for rules in std.sorted_rules(ml.major)
        ]

    catalog = {
        "@context": {"cairn": "https://standards.openpreservation.org/schemas/"},
        "generated_at": _now_iso(),
        "generator": f"cairn/{__version__}",
        "site": BASE_URL,
        "standards": [
            {
                "id": std.id,
                "kind": std.kind,
                "title": std.title,
                "summary": std.summary,
                "url": f"{BASE_URL}/{std.id}",
                "steward": {
                    "org": std.steward.org,
                    "homepage": std.steward.homepage,
                    "github": std.steward.github,
                },
                "major_lines": [
                    {
                        "major": ml.major,
                        **({"namespace": std.namespace_for(ml.major)} if std.has_namespace else {}),
                        "latest": ml.latest,
                        "latest_url": f"{BASE_URL}/{std.id}/v{ml.latest}",
                        **_rules_pointer(std, ml.major, site_dir(root)),
                    }
                    for ml in std.sorted_major_lines()
                ],
                "releases": [
                    {
                        "version": rel.version,
                        **state_json(rel),
                        "released": rel.released,
                        "url": f"{BASE_URL}/{std.id}/{rel.slug}",
                        "artifacts": artifact_json(std, rel),
                    }
                    for rel in std.sorted_releases()
                ],
                "rules": rules_json(std),
            }
            for std in standards
        ],
    }
    return json.dumps(catalog, indent=2) + "\n"
