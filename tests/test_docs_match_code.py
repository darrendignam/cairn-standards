"""The runbook is part of the contract, so drift from it is a defect like any other.

cli.py states that every operator-facing marker is printed by cairn itself "so the runbooks
have one source for them". That only holds if the runbook actually lists them. Four markers
were added in one session and none reached the docs, and an exit code was added to both the
CLI and the shell loop while the documented table kept saying there were four. Nothing
noticed, because prose is the one part of the system nothing executes.

Three successive versions of this file tried to find the markers by pattern-matching the
source, and each was blind to a shape it had not anticipated - most recently to
`CORRUPTED FILE(S) RESTORED`, `DAMAGED RECORD(S) REBUILT` and `WRITE-ONCE VIOLATION`, all
three of which had already shipped undocumented while this suite reported green.

So the direction is reversed. cairn.markers.Marker is the registry, the code can only print
its members, and the first test below asks whether every member is documented - a question
no regex can be blind to. The pattern-matching is kept, demoted to a backstop against a
marker written as a literal instead of added to the registry, which is the only way one can
still escape.
"""

from __future__ import annotations

import ast
import dataclasses
import html
import posixpath
import re
from pathlib import Path

import pytest
import yaml

from cairn import cli
from cairn.config import find_root
from cairn.markers import Marker
from cairn.sync import SyncStats
from cairn.config import RELEASE_PAGE_NAME
from cairn.config import GENERATED_NAMES
from cairn.config import LATEST_SEGMENT, RULES_SEGMENT

ROOT = find_root(Path(__file__).resolve().parent)
SOURCES = sorted((ROOT / "src" / "cairn").glob("*.py"))
REGISTRY = ROOT / "src" / "cairn" / "markers.py"
SYNC_LOOP = ROOT / "deploy" / "sync-loop.sh"
WEB_ENTRYPOINT = ROOT / "deploy" / "web-entrypoint.sh"
# Every document a reader could reasonably be in when they meet a marker or an exit code.
# Globbed rather than listed, because the checks below are about whether a fact is written down
# somewhere a person will find it, not about which file holds it - and a doc set that cannot be
# reorganised without a test edit is one that stops being reorganised.
RUNBOOKS = sorted((ROOT / "docs").glob("*.md")) + [ROOT / "README.md", ROOT / "CONTRIBUTING.md"]

MARKERS = {m.value for m in Marker}

# A marker-shaped string: two or more shouted words, where a word may carry the parentheses,
# hyphens and digits that successive versions of this scan were blind to. Deliberately wider
# than the markers themselves, because its job is to catch a marker nobody registered.
_SHOUTED = r"[A-Z][A-Z0-9()-]+"
MARKER_SHAPED = re.compile(rf"{_SHOUTED}(?: {_SHOUTED})+")

# Shouted phrases that are not markers. Listed rather than pattern-excluded so that adding one
# is a deliberate act with a reason attached, which is what the scan is for.
NOT_MARKERS = {
    "RELAX NG",  # render.ROLE_LABELS: the human name of a schema language, shown on a page.
    "W3C XML",   # render.ROLE_LABELS: "W3C XML Schema (XSD)", the same, and the reason digits
                 # are allowed above - without them "SHA256 MISMATCH" would slip past entirely.
}


# The loop prints markers of its own and an operator greps one log, not two. Everything it
# shows a human goes through its log() helper, so that is what is scanned: outside it the
# script is full of shouted words that are shell (`trap ... TERM INT`, the exit-code names).
SHELL_LOG_CALL = re.compile(r'log "([^"]*)"')
SHELL_ECHO_CALL = re.compile(r'echo "([^"]*)"')


def _emitted_strings(source: Path) -> set[str]:
    """Every string literal a module could print, excluding its docstrings.

    Scanning the raw file text meant ordinary prose failed the suite: "the HTTP GET path" or
    "the JSON API returns" in any comment is two shouted words, and the author's only way out
    was to add it to NOT_MARKERS, a set reserved for deliberate exceptions with a reason.
    Comments and docstrings cannot reach a log, so the scan has no business reading them.
    """
    tree = ast.parse(source.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    }

def _runbook_text() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in RUNBOOKS)


def _exit_code_row(code: int) -> str | None:
    """The documented meaning of one exit code, from wherever the doc set states it."""
    match = re.search(rf"^\| {code} \| (.+)\|$", _runbook_text(), re.MULTILINE)
    return match.group(1) if match else None


@pytest.mark.parametrize("marker", sorted(MARKERS))
def test_every_marker_is_documented(marker):
    """Every marker cairn can print is one an operator may have to act on.

    Parametrised rather than aggregated so a failure names the marker rather than a list.
    """
    assert marker in _runbook_text(), (
        f"{marker!r} can reach a deployment log with no entry in any document. "
        f"Add it to the operator reference, which is where people are sent to look one up."
    )


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_no_source_spells_out_a_marker_it_could_import(source):
    """The registry is only authoritative if nothing routes around it.

    A marker written as a literal at the print site is exactly what shipped undocumented three
    times: it reaches the log, and nothing that checks the docs has any way to know it exists.

    Emitted strings only, like its sibling below. Comments and docstrings cannot reach a log,
    and prose explaining why a guard exists naturally wants to name the marker it produces;
    reading the raw text forced that prose to spell the name as `Marker.X`, which reads as an
    implementation detail in a sentence written for a human.
    """
    if source == REGISTRY:
        return
    emitted = _emitted_strings(source)
    restated = sorted(m for m in MARKERS if any(m in s for s in emitted))
    assert not restated, (
        f"{source.name} spells out {restated} instead of using cairn.markers.Marker. "
        f"The docs check reads the registry, so a literal here is invisible to it."
    )


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_no_source_prints_an_unregistered_marker(source):
    """The backstop: a marker-shaped string that is not in the registry is either a new marker
    nobody registered, or a shouted phrase that needs listing in NOT_MARKERS with a reason."""
    found = {m.group(0) for s in _emitted_strings(source) for m in MARKER_SHAPED.finditer(s)}
    unknown = sorted(found - MARKERS - NOT_MARKERS)
    assert not unknown, (
        f"{source.name} contains marker-shaped strings that are not in cairn.markers.Marker: "
        f"{unknown}. Register them, or add them to NOT_MARKERS with a reason."
    )


def test_the_scan_ignores_prose_and_still_sees_what_gets_printed(tmp_path):
    """The scan reads what a module can print, not what it says about itself.

    Reading the raw file text made any comment containing two shouted words fail the suite,
    with NOT_MARKERS - a set for deliberate exceptions - as the only way out.
    """
    module = tmp_path / "sample.py"
    module.write_text(
        '''"""A docstring mentioning the HTTP GET path and the JSON API."""
# A comment about TLS SNI termination.
VALUE = "SOMETHING SHOUTED"


def f():
    """Another docstring naming the XML SCHEMA rules."""
    return "AND ONE MORE"
''',
        encoding="utf-8",
    )

    emitted = _emitted_strings(module)
    assert emitted == {"SOMETHING SHOUTED", "AND ONE MORE"}, emitted


def test_the_shell_loop_only_logs_registered_markers():
    """sync-loop.sh cannot import the registry, so it is pinned to it from this side."""
    logged = SHELL_LOG_CALL.findall(SYNC_LOOP.read_text(encoding="utf-8"))
    found = {m.group(0) for line in logged for m in MARKER_SHAPED.finditer(line)}
    unknown = sorted(found - MARKERS - NOT_MARKERS)
    assert not unknown, f"deploy/sync-loop.sh logs unregistered markers: {unknown}"
    assert Marker.BUILD_FAILED in found, (
        "the scan found no known marker in sync-loop.sh's log() calls; if that is empty the "
        "guard is blind to the one file here that cannot be checked by import"
    )


def test_the_web_entrypoint_only_logs_registered_markers():
    """web-entrypoint.sh cannot import the registry either, and it logs with plain echo."""
    logged = SHELL_ECHO_CALL.findall(WEB_ENTRYPOINT.read_text(encoding="utf-8"))
    found = {m.group(0) for line in logged for m in MARKER_SHAPED.finditer(line)}
    unknown = sorted(found - MARKERS - NOT_MARKERS)
    assert not unknown, f"deploy/web-entrypoint.sh logs unregistered markers: {unknown}"
    assert Marker.ROUTES_REJECTED in found, "the scan found ROUTES REJECTED nowhere in the entrypoint"


def test_the_exit_code_table_describes_the_unit_the_code_counts():
    """Code 5 means the run established nothing, and what "nothing" is counted in moved from
    standards to releases when a failing release stopped abandoning its siblings, then to
    publications when rules revisions joined the same pass. The table, the constant's comment
    and the shell loop all went on saying "every standard failed", which is now false for a
    standard with one bad release and two good ones - the drift this module exists to catch, in
    the row it is most expensive to misread.

    The word is read off the counter rather than written here, so renaming the counter without
    touching the table fails instead of quietly re-introducing the drift.
    """
    counter = next(f.name for f in dataclasses.fields(SyncStats) if f.name.endswith("_failed"))
    unit = counter.removesuffix("s_failed")
    row = _exit_code_row(cli.EXIT_NOTHING_SUCCEEDED)
    assert row, "exit code 5 has no row"
    assert unit in row, (
        f"the row for 5 says {row!r}; nothing_succeeded counts {unit}s, not standards"
    )


def test_the_cache_map_knows_every_generated_file_in_a_publication_directory():
    """nginx.conf decides which files under a publication URL may be cached for a year.

    A release directory holds write-once artifacts, which are immutable and should be, beside
    files the sync and the render rewrite - so the cache map names the second group to keep
    them short-lived. That list is a third copy of a decision config.RELEASE_PAGE_NAME and
    config.GENERATED_NAMES were introduced to hold once, and nothing compared them. Changing the
    constant - the change it exists to make safe - would drop the release page into the
    `immutable` arm one line below: a year-long, unrecallable cache on a page re-rendered
    whenever a template changes.

    Every such group, not the first one found. A rules revision directory holds the same three
    generated files under a differently-shaped URL and therefore needs its own entry; checking
    only the first match would have let that second copy list something else entirely while
    this test kept reporting on the release one.
    """
    groups = re.findall(r"\(([^)]*)\)\?\$", "\n".join(_cache_map()))
    assert groups, "the cache map no longer has a group naming the re-rendered files"
    for group in groups:
        named = set(group.replace("\\", "").split("|"))
        assert named == set(GENERATED_NAMES), (
            f"nginx.conf caches {sorted(named)} as short-lived, but the sync treats "
            f"{sorted(GENERATED_NAMES)} as generated. A file in one list and not the other is "
            f"either cached for a year by mistake or reaped by mistake."
        )


def _cache_map() -> list[str]:
    """The `$cairn_cache` map's own lines, so a comment mentioning a path cannot be read as a
    rule about it."""
    conf = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(conf) if line.strip().endswith("$cairn_cache {"))
    end = next(i for i, line in enumerate(conf[start:], start) if line.strip() == "}")
    return conf[start:end]  # the `map ... {` line included, so its source variable is readable


@pytest.mark.parametrize(
    "shape",
    [r"v[0-9]+\.[0-9]+\.[0-9]+/", rf"v[0-9]+/{RULES_SEGMENT}/[^/]+/"],
    ids=["release", "rules-revision"],
)
def test_every_frozen_url_shape_is_cached_as_immutable(shape):
    """A shape with no immutable arm serves permanent bytes as if they might change.

    The rules paths carry a bare major (`v4`), not a dotted version, so they match neither of
    the release entries and would silently take the 300s default - correct, but wrong about
    what it is describing, and it costs a fetch of every rules file on every request.
    """
    assert any(shape in line and "immutable" in line for line in _cache_map()), (
        f"no immutable cache entry matches {shape}"
    )


def test_the_draft_marker_the_routes_set_is_the_one_the_cache_map_reads():
    """Two halves of one decision, in two files that cannot import each other.

    `cairn build` generates `set $cairn_mutable mutable;` for every draft; `deploy/nginx.conf`
    keys its cache map on that variable. Rename it on either side and nothing fails loudly:
    nginx starts, every URL still answers, and drafts quietly go back to being cached for a
    year - the exact failure this pair was introduced to end.
    """
    from cairn.manifest import Artifact, Lifecycle, MajorLine, Release, Source, Standard, Steward
    from cairn.nginx import render_routes

    draft = Standard(
        id="demo", title="Demo", summary="s", steward=Steward(org="x"),
        source=Source(type="github", repo="o/r", ref="main"),
        major_lines=[MajorLine(major=1, latest="1.0.0")],
        releases=[Release(version="1.0.0", lifecycle=Lifecycle.DRAFT, artifacts=[
            Artifact(name="demo.xsd", role="schema", from_="repo", path="demo.xsd")])],
    )
    published = dataclasses.replace(
        draft, releases=[dataclasses.replace(draft.releases[0], lifecycle=Lifecycle.PUBLISHED, ref="v1.0.0")]
    )
    # Only what a draft adds over the same release published. Other variables are set for
    # other reasons (`$cairn_vary` on every namespace URL), and are not the draft's marker.
    generated = set(re.findall(r"set (\$[a-z_]+) ", render_routes([draft]))) - set(
        re.findall(r"set (\$[a-z_]+) ", render_routes([published]))
    )
    assert generated, "no draft is marked at all; every draft would be cached as immutable"

    source = next(line for line in _cache_map() if line.strip().endswith("$cairn_cache {"))
    for variable in set(generated):
        assert variable in source, (
            f"the routes set {variable}, but the cache map keys on {source.strip()!r}. "
            f"A draft would be cached as if it were frozen."
        )


def test_the_moving_rules_pointer_is_matched_before_the_immutable_rules_rule():
    """`latest` sits at the same depth as a revision, so the immutable rule matches it too.

    nginx takes the first map entry that matches, so ordering is the whole guard. Below the
    immutable rule, the pointer every citation is told to use would be cached for a year, which
    pins each reader to whichever revision was current the first time they asked - and there is
    no way to recall it.
    """
    lines = _cache_map()
    pointer = next(i for i, line in enumerate(lines) if f"{RULES_SEGMENT}/{LATEST_SEGMENT}" in line)
    frozen = next(
        i for i, line in enumerate(lines)
        if rf"v[0-9]+/{RULES_SEGMENT}/[^/]+/" in line and "immutable" in line
    )
    assert pointer < frozen, "the immutable rules rule is matched before the latest pointer"


@pytest.mark.parametrize(
    "code",
    sorted({cli.EXIT_OK, cli.EXIT_INCOMPLETE, cli.EXIT_ATTENTION, cli.EXIT_STANDARD_FAILED,
            cli.EXIT_NOTHING_SUCCEEDED}),
)
def test_every_exit_code_has_a_documented_row(code):
    """The contract lives in three places. Two are pinned to each other by a test in
    test_cli.py; this pins the third, which had already drifted by one row."""
    assert _exit_code_row(code), (
        f"exit code {code} is returned by cairn but has no row in any exit-code table"
    )


def test_nginx_serves_the_release_page_the_render_actually_writes():
    """config.RELEASE_PAGE_NAME exists so the render and the sync's orphan reaper cannot
    disagree about the filename, and its docstring names a copy elsewhere as the hazard. Two
    copies live in deploy/nginx.conf, which is static and cannot import the constant, so the
    comparison has to happen here.

    The cache-map test above does not cover this: RELEASE_PAGE_NAME flows into GENERATED_NAMES,
    so renaming the constant keeps that test green while `index` and `try_files` still name the
    old file - and every release directory answers 404.
    """
    conf = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    directives = [
        line.strip() for line in conf.splitlines()
        if line.strip().startswith(("index ", "try_files "))
    ]
    assert directives, "nginx.conf no longer resolves a directory to a page at all"
    for directive in directives:
        assert RELEASE_PAGE_NAME in directive, (
            f"nginx.conf serves '{directive}', but the render writes {RELEASE_PAGE_NAME!r}. "
            f"Every release directory would answer 404."
        )


def test_the_docs_do_not_cite_symbols_the_code_no_longer_has():
    """The runbook's reference section names the symbols a maintainer is told to go and read.
    `MUTABLE_STATUSES` outlived its deletion there by a whole commit titled 'pin the docs to
    the code', because nothing compared the two."""
    import re

    source = "".join(
        (ROOT / "src" / "cairn" / name).read_text(encoding="utf-8")
        for name in ("manifest.py", "sync.py", "config.py", "util.py", "cli.py", "markers.py")
    )
    for doc in sorted((ROOT / "docs").glob("*.md")) + [ROOT / "CONTRIBUTING.md"]:
        text = doc.read_text(encoding="utf-8")
        # Backticked ALL_CAPS or CamelCase names attributed to a src/cairn file on the same line.
        for line in text.splitlines():
            if "src/cairn/" not in line:
                continue
            for symbol in re.findall(r"`([A-Z][A-Za-z0-9_]{3,})`", line):
                assert symbol in source, (
                    f"{doc.name} sends a reader to src/cairn for `{symbol}`, which no longer exists"
                )


def test_the_docs_agree_with_the_exit_code_a_publication_actually_returns():
    """Both runbook pages said a publication exits 3, which it deliberately does not: the image
    build stage runs `cairn all` against an empty document root, where every published release
    publishes, so that would have made the image unbuildable. An operator alerting on exit 3 to
    catch a rebuilt release would have seen nothing."""
    from cairn.cli import EXIT_ATTENTION

    # The condition line itself, not a span: `if stats.restored` also opens the summary block
    # further up, and anchoring there swallowed the VERSION PUBLISHED print and always matched.
    cli = (ROOT / "src" / "cairn" / "cli.py").read_text(encoding="utf-8")
    before_return = cli[: cli.index("return EXIT_ATTENTION")]
    condition = [line for line in before_return.splitlines() if line.strip().startswith("if ")][-1]
    assert "stats.published" not in condition, (
        f"a publication now raises the exit code ({condition.strip()}); the docs and the image "
        f"build stage both assume it does not"
    )

    for doc in RUNBOOKS:
        for line in doc.read_text(encoding="utf-8").splitlines():
            if "VERSION PUBLISHED" in line and "exit" in line:
                assert f"exits {EXIT_ATTENTION}" not in line, f"{doc.name}: {line.strip()}"


def test_the_documented_chown_can_change_an_owner():
    """`docker compose run` takes the service's settings, and the syncer drops every capability,
    so the recovery command for volumes a root syncer wrote fails with `Operation not
    permitted` - even as root - unless it adds back the one capability chown uses."""
    syncer = yaml.safe_load((ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["syncer"]
    dropped = set(syncer.get("cap_drop") or [])
    commands = [line.strip() for line in _runbook_text().splitlines() if "--entrypoint chown" in line]
    print(f"syncer drops {sorted(dropped)}; documented: {commands}")
    assert commands, "the runbook no longer says how to hand root-owned volumes to the syncer"
    if dropped & {"ALL", "CHOWN"}:
        for command in commands:
            assert "--cap-add CHOWN" in command, f"this cannot change an owner: {command}"


def test_the_stamp_the_runbook_says_to_delete_is_the_one_the_loop_reads():
    """Forcing a verify means deleting the loop's stamp. A documented path that has drifted from
    the loop's deletes nothing and says nothing, and the next cycle is a plain sync."""
    loop = SYNC_LOOP.read_text(encoding="utf-8")
    stamp_name = re.search(r'VERIFY_STAMP="\$\{VERIFY_STAMP:-\$\(dirname "\$CAIRN_ROUTES_FILE"\)/([^}"]+)\}"', loop)
    routes = re.search(r"CAIRN_ROUTES_FILE=(\S+)", (ROOT / "deploy" / "Dockerfile.syncer").read_text(encoding="utf-8"))
    assert stamp_name and routes, "the stamp is no longer kept beside the routes file"
    stamp = posixpath.join(posixpath.dirname(routes.group(1)), stamp_name.group(1))
    deletions = re.findall(r"\brm (\S*cairn-last-verify\S*)", _runbook_text())
    print(f"the loop reads {stamp}; the runbook deletes {deletions}")
    assert deletions, "the runbook does not say how to force a verify"
    assert set(deletions) == {stamp}, f"the loop reads {stamp}, but the runbook deletes {deletions}"


WITHDRAWN_BESIDE_CURRENT = """
  - version: 1.0.1
    lifecycle: published
    served: false
    ref: v1.0.1
    artifacts:
      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }
"""


def test_the_410_page_sends_readers_somewhere_that_still_answers(tmp_path):
    """The 410 page said a withdrawn version's landing page might explain the withdrawal, but
    the 410 rule covers that page too: `/demo/v1.0.1` answers 410. Every place the page names
    now has to be served, and has to list the withdrawn version."""
    from fakes import MANIFEST, workspace

    from cairn.config import site_dir
    from cairn.manifest import load_all
    from cairn.nginx import render_routes
    from cairn.render import render_site

    root = workspace(tmp_path / "ws", {"demo": MANIFEST + WITHDRAWN_BESIDE_CURRENT})
    standards = load_all(root)
    render_site(standards, root, log=lambda *a: None)
    site = site_dir(root)
    gone = re.findall(r'location ~ "([^"]+)" \{ return 410; \}', render_routes(standards, site))
    assert any(re.match(rule, "/demo/v1.0.1") for rule in gone), f"the withdrawn release is not 410: {gone}"

    page = (site / "410.html").read_text(encoding="utf-8")
    named = [html.unescape(code).replace("<standard>", "demo") for code in re.findall(r"<code>([^<]+)</code>", page)]
    print(f"410 rules {gone}; the 410 page names {named}")
    assert named, "the 410 page names no page to go to instead"
    for path in named:
        assert not any(re.match(rule, path) for rule in gone), f"the 410 page sends readers to {path}, which is 410 too"
        listing = (site / path.strip("/") / "index.html").read_text(encoding="utf-8")
        assert "v1.0.1" in listing and "withdrawn" in listing, f"{path} does not list the withdrawn version"
