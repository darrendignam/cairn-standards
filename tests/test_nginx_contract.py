"""Serving-layer contract tests: the URL promises kept by nginx rather than by Python.

The other tests cover manifests and the freeze logic. But most of what README calls "the URL
contract" is enforced by deploy/nginx.conf and the generated routes: which URLs resolve at
all, what media type they carry, and which of them a client may cache forever. None of that
is reachable from a unit test, which is how a redirect loop on every release page reached
production unnoticed.

So this boots the real nginx config over a synthetic site tree. It needs docker and skips
without it. The tree is built here rather than taken from site/, so the test needs no network
and does not depend on a prior `cairn sync`.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from cairn.manifest import Kind, Lifecycle, Artifact, MajorLine, Release, RuleSet, Source, Standard, Steward
from cairn.nginx import render_routes
from cairn.util import _EXT_MEDIA_TYPES, SITE_LOCK_NAME, TEMP_PREFIX

REPO_ROOT = Path(__file__).resolve().parents[1]
# Read from the web image's Dockerfile, so these tests always run the nginx that ships and a
# bump there (Dependabot's, typically) cannot leave them exercising the previous line.
NGINX_IMAGE = re.search(
    r"^FROM (nginx:\S+) AS runtime$", (REPO_ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8"), re.M
).group(1)
CONTAINER_NAME = "cairn-contract-test"


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _docker_available(), reason="docker is required to run nginx")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Published in the manifest, not yet frozen on disk: the draft's record, then no record at all.
UNFROZEN_RELEASES = {"1.2.0": Lifecycle.DRAFT, "1.3.0": None}
UNFROZEN_REVISIONS = {"2026-12": Lifecycle.DRAFT, "2027-01": None}


def _standard() -> Standard:
    """One standard, one major line, one release and two rules revisions.

    The second revision is withdrawn, which is the case only declaration order gets right: its
    files are still on disk, because withdrawing does not delete what was published.
    """
    rules = [Artifact(name="demo.sch", role="schematron", from_="repo", path="demo.sch")]
    return Standard(
        id="demo",
        title="Demo Standard",
        summary="s",
        steward=Steward(org="x"),
        source=Source(type="github", repo="o/r", ref="main"),
        major_lines=[MajorLine(major=1, latest="1.0.0")],
        releases=[
            Release(
                version="1.0.0",
                lifecycle=Lifecycle.PUBLISHED,
                ref="v1.0.0",
                artifacts=[Artifact(name="demo.xsd", role="schema", from_="repo", path="demo.xsd")],
            ),
            # A draft, which has the same URL shape as the frozen release above and must not be
            # cached the same way: its bytes are re-fetched from a branch every cycle.
            Release(
                version="1.1.0",
                lifecycle=Lifecycle.DRAFT,
                artifacts=[Artifact(name="demo.xsd", role="schema", from_="repo", path="demo.xsd")],
            ),
            # Merged as published, but the sync that would freeze them has not succeeded: on
            # disk, one still holds the draft's bytes and record, the other files and no record.
            *(
                Release(
                    version=version,
                    lifecycle=Lifecycle.PUBLISHED,
                    ref=f"v{version}",
                    artifacts=[Artifact(name="demo.xsd", role="schema", from_="repo", path="demo.xsd")],
                )
                for version in UNFROZEN_RELEASES
            ),
        ],
        rules=[
            RuleSet(revision="2026-07", applies_to=1, lifecycle=Lifecycle.PUBLISHED,
                    ref="RULES-2026-07", artifacts=rules),
            RuleSet(revision="2026-09", applies_to=1, lifecycle=Lifecycle.PUBLISHED,
                    ref="RULES-2026-09", served=False, artifacts=rules),
            RuleSet(revision="2026-11", applies_to=1, lifecycle=Lifecycle.DRAFT, artifacts=rules),
            *(
                RuleSet(revision=revision, applies_to=1, lifecycle=Lifecycle.PUBLISHED,
                        ref=f"RULES-{revision}", artifacts=rules)
                for revision in UNFROZEN_REVISIONS
            ),
        ],
    )


def _document_standard() -> Standard:
    """A standard of files people read, with no XML vocabulary and so no namespace."""
    return Standard(
        id="model",
        title="A Model",
        summary="s",
        kind=Kind.DOCUMENT,
        steward=Steward(org="x"),
        source=Source(type="github", repo="o/model", ref="main"),
        major_lines=[MajorLine(major=1, latest="1.0.0")],
        releases=[
            Release(
                version="1.0.0",
                lifecycle=Lifecycle.PUBLISHED,
                ref="v1.0.0",
                artifacts=[
                    Artifact(name="model-guide.pdf", role="documentation", from_="repo", path="guide.pdf"),
                    Artifact(name="model-template.xlsm", role="other", from_="repo", path="template.xlsm"),
                ],
            ),
        ],
    )


def _record(lifecycle: Lifecycle, name: str) -> str:
    """A provenance record of the shape the sync writes, which the routes now read."""
    return json.dumps({"standard": "demo", "lifecycle": str(lifecycle), "artifacts": [{"name": name, "sha256": "0"}]})


def _write_site(root: Path) -> None:
    """The file layout `cairn build` produces, reduced to what the routes touch."""
    release = root / "demo" / "v1.0.0"
    release.mkdir(parents=True)
    (release / "index.html").write_text("<html><body>release</body></html>", encoding="utf-8")
    (release / "demo.xsd").write_text('<?xml version="1.0"?><schema/>', encoding="utf-8")
    (release / "provenance.json").write_text(_record(Lifecycle.PUBLISHED, "demo.xsd"), encoding="utf-8")
    (release / "SHA256SUMS").write_text("0  demo.xsd\n", encoding="utf-8")

    document = root / "model" / "v1.0.0"
    document.mkdir(parents=True)
    (document / "index.html").write_text("<html><body>model release</body></html>", encoding="utf-8")
    (document / "model-guide.pdf").write_bytes(b"%PDF-1.7\n")
    (document / "model-template.xlsm").write_bytes(b"PK\x03\x04")
    (document / "provenance.json").write_text(_record(Lifecycle.PUBLISHED, "model-guide.pdf"), encoding="utf-8")

    draft = root / "demo" / "v1.1.0"
    draft.mkdir(parents=True)
    (draft / "index.html").write_text("<html><body>draft release</body></html>", encoding="utf-8")
    (draft / "demo.xsd").write_text('<?xml version="1.0"?><schema/>', encoding="utf-8")

    unfrozen = {f"demo/v{version}": (lifecycle, "demo.xsd") for version, lifecycle in UNFROZEN_RELEASES.items()}
    unfrozen |= {f"demo/v1/schematron/{revision}": (lifecycle, "demo.sch")
                 for revision, lifecycle in UNFROZEN_REVISIONS.items()}
    for unit, (lifecycle, name) in unfrozen.items():
        directory = root / unit
        directory.mkdir(parents=True)
        (directory / "index.html").write_text("<html><body>not yet frozen</body></html>", encoding="utf-8")
        (directory / name).write_text('<?xml version="1.0"?><schema/>', encoding="utf-8")
        if lifecycle:
            (directory / "provenance.json").write_text(_record(lifecycle, name), encoding="utf-8")

    for revision in ("2026-07", "2026-09", "2026-11"):
        rules = root / "demo" / "v1" / "schematron" / revision
        rules.mkdir(parents=True)
        (rules / "index.html").write_text("<html><body>rules</body></html>", encoding="utf-8")
        (rules / "demo.sch").write_text('<?xml version="1.0"?><schema/>', encoding="utf-8")
        lifecycle = Lifecycle.DRAFT if revision == "2026-11" else Lifecycle.PUBLISHED
        (rules / "provenance.json").write_text(_record(lifecycle, "demo.sch"), encoding="utf-8")
        (rules / "SHA256SUMS").write_text("0  demo.sch\n", encoding="utf-8")

    ns = root / "demo" / "_ns"
    ns.mkdir(parents=True)
    (ns / "v1.xhtml").write_text('<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"/>', encoding="utf-8")

    (root / "demo" / "index.html").write_text("<html><body>standard</body></html>", encoding="utf-8")
    (root / "index.html").write_text("<html><body>registry</body></html>", encoding="utf-8")
    (root / "404.html").write_text("<html><body>not found</body></html>", encoding="utf-8")
    # Both error pages, because nginx answers 404 for a 410 whose error_page target is missing.
    # Without this file a withdrawn publication looks like an unknown URL, which is the one
    # distinction the 410 exists to make.
    (root / "410.html").write_text("<html><body>gone</body></html>", encoding="utf-8")

    # What a syncer killed between creating a temp file and renaming it leaves behind. It is
    # reaped on the next run, but it must not be reachable in the meantime - and one of these
    # sits under a generated route's prefix, which is where the guard's ordering matters.
    (root / f"{TEMP_PREFIX}leftover").write_text("partial", encoding="utf-8")
    (release / f"{TEMP_PREFIX}leftover").write_text("partial", encoding="utf-8")
    (root / SITE_LOCK_NAME).write_text("", encoding="utf-8")

    # Published here once and since deleted from the manifest, by a route that skipped the
    # pull-request gate: a release, a rules revision, and a whole standard.
    for unit, name in (("demo/v0.9.0", "demo.xsd"), ("demo/v1/schematron/2026-03", "demo.sch"),
                       ("retired/v1.0.0", "retired.xsd")):
        removed = root / unit
        removed.mkdir(parents=True)
        (removed / name).write_text('<?xml version="1.0"?><schema/>', encoding="utf-8")
        (removed / "index.html").write_text("<html><body>removed</body></html>", encoding="utf-8")
        (removed / "provenance.json").write_text(_record(Lifecycle.PUBLISHED, name), encoding="utf-8")
    (root / "retired" / "index.html").write_text("<html><body>retired</body></html>", encoding="utf-8")

    probes = root / "types"
    probes.mkdir()
    for ext in _EXT_MEDIA_TYPES:
        (probes / f"probe{ext}").write_text("x", encoding="utf-8")


@pytest.fixture(scope="module")
def base_url(tmp_path_factory) -> str:
    workspace = tmp_path_factory.mktemp("serving")
    site, conf = workspace / "site", workspace / "conf"
    site.mkdir()
    conf.mkdir()
    _write_site(site)
    # With the document root, as `cairn build` generates them: some answers depend on the disk.
    (conf / "cairn-routes.conf").write_text(render_routes([_standard(), _document_standard()], site), encoding="utf-8")

    port = _free_port()
    subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True)
    started = subprocess.run(
        [
            "docker", "run", "-d", "--name", CONTAINER_NAME,
            "-p", f"127.0.0.1:{port}:8080",
            "-v", f"{site}:/usr/share/nginx/html:ro",
            "-v", f"{conf}:/etc/nginx/cairn:ro",
            "-v", f"{REPO_ROOT / 'deploy' / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
            "-v", f"{REPO_ROOT / 'deploy' / 'mime.types'}:/etc/nginx/mime.types:ro",
            NGINX_IMAGE,
        ],
        capture_output=True,
        text=True,
    )
    assert started.returncode == 0, f"could not start nginx: {started.stderr}"

    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                if httpx.get(f"{url}/healthz", timeout=1.0).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            logs = subprocess.run(["docker", "logs", CONTAINER_NAME], capture_output=True, text=True)
            pytest.fail(f"nginx never became healthy: {logs.stdout}\n{logs.stderr}")
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER_NAME], capture_output=True)


@pytest.fixture(scope="module")
def client(base_url):
    with httpx.Client(base_url=base_url, follow_redirects=False, timeout=5.0) as c:
        yield c


@pytest.mark.parametrize(
    "path",
    ["/demo/v1.0.0", "/demo/v1.0.0/", "/demo/v1.0.0/index.html", "/demo", "/demo/", "/"],
)
def test_pages_resolve_without_redirecting(client, path):
    """Regression: a directory URI used to be answered with a 301 to itself.

    nginx's append-a-slash redirect is relative here (`absolute_redirect off`), so once any
    layer in front normalises the trailing slash away, client and origin bounce the same URL
    between them forever. Neither spelling may redirect.
    """
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} answered {resp.status_code} -> {resp.headers.get('location')}"
    assert "location" not in resp.headers


@pytest.mark.parametrize("ext", sorted(_EXT_MEDIA_TYPES))
def test_every_recorded_media_type_is_the_one_served(client, ext):
    """provenance.json, catalog.json and every page state a file's media type from
    _EXT_MEDIA_TYPES, and nginx serves it from deploy/mime.types. Nothing tied the two together:
    `.xml` was recorded as application/xml and served as text/xml."""
    served = client.get(f"/types/probe{ext}").headers["content-type"].split(";")[0]
    assert served == _EXT_MEDIA_TYPES[ext], f"{ext}: recorded {_EXT_MEDIA_TYPES[ext]}, served {served}"


def test_the_mime_table_loads_without_warnings():
    """Redefining an extension in a second `types` block warns on every config test, which is
    why Cairn owns its table rather than extending nginx's."""
    checked = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "nginx",
         "-v", f"{REPO_ROOT / 'deploy' / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
         "-v", f"{REPO_ROOT / 'deploy' / 'mime.types'}:/etc/nginx/mime.types:ro",
         NGINX_IMAGE, "-t"],
        capture_output=True, text=True,
    )
    assert checked.returncode == 0, checked.stderr
    assert "[warn]" not in checked.stderr, checked.stderr


def _vary(resp) -> set[str]:
    return {token.strip().lower() for value in resp.headers.get_list("vary") for token in value.split(",")}


@pytest.mark.parametrize("accept, status", [("text/html", 200), ("application/xml", 303)])
def test_the_negotiated_namespace_url_varies_on_accept(client, accept, status):
    """`/<id>/vN` answers a page or a redirect depending on Accept. Without `Vary: Accept` a
    shared cache keeps whichever it saw first: browsers get the 303, or XML tools the page."""
    resp = client.get("/demo/v1", headers={"Accept": accept})
    assert resp.status_code == status
    assert "accept" in _vary(resp), resp.headers.get_list("vary")
    assert resp.headers["access-control-allow-origin"] == "*", "the Vary header displaced CORS"


def test_urls_that_do_not_negotiate_do_not_vary_on_accept(client):
    for path in ("/demo/v1.0.0/demo.xsd", "/demo/v1.0.0", "/demo"):
        resp = client.get(path, headers={"Accept": "application/xml"})
        assert "accept" not in _vary(resp), (path, resp.headers.get_list("vary"))


@pytest.mark.parametrize(
    "path",
    [
        "/demo/v0.9.0", "/demo/v0.9.0/demo.xsd",
        "/demo/v1/schematron/2026-03", "/demo/v1/schematron/2026-03/demo.sch",
        "/retired", "/retired/v1.0.0/retired.xsd",
    ],
)
def test_what_the_manifests_no_longer_describe_is_gone(client, path):
    """The routes were generated from the manifests alone and `location /` serves whatever is on
    disk, so a deleted entry's files kept answering 200 with a year-long immutable cache. The
    rules revision is the case only ordering gets right: the live standard's subtree rule
    matches it too."""
    resp = client.get(path)
    assert resp.status_code == 410, f"{path} answered {resp.status_code}"


def test_what_the_manifests_still_describe_is_untouched(client):
    for path in ("/demo/v1.0.0/demo.xsd", "/demo/v1/schematron/2026-07/demo.sch", "/demo"):
        assert client.get(path).status_code == 200, path


def test_a_schema_carries_no_charset_of_ours(client):
    """Under RFC 7303 a charset on the header overrides the XML declaration, so labelling a
    schema utf-8 would make a conforming client misread any schema that is not."""
    resp = client.get("/demo/v1.0.0/demo.xsd")
    assert resp.headers["content-type"] == "application/xml", resp.headers["content-type"]


def test_pages_cairn_writes_still_declare_utf8(client):
    assert "charset=utf-8" in client.get("/demo/v1", headers={"Accept": "text/html"}).headers["content-type"]


def test_replicated_artifacts_are_immutable(client):
    """Write-once bytes at a version URL can be cached forever - that is the whole point."""
    resp = client.get("/demo/v1.0.0/demo.xsd")
    assert resp.status_code == 200
    assert "immutable" in resp.headers["cache-control"]
    assert resp.headers["content-type"].startswith("application/xml")


@pytest.mark.parametrize(
    "path", ["/demo/v1.0.0", "/demo/v1.0.0/", "/demo/v1.0.0/index.html", "/demo/v1.0.0/provenance.json", "/demo/v1.0.0/SHA256SUMS"]
)
def test_generated_files_stay_revalidatable(client, path):
    """These live under a version directory but are re-rendered by build and sync.

    An immutable year-long TTL on them cannot be recalled: a client that has cached one never
    asks again, so a corrected page or a re-synced provenance record never reaches it.
    """
    assert "immutable" not in client.get(path).headers["cache-control"]


def test_namespace_document_is_xhtml_for_browsers(client):
    resp = client.get("/demo/v1", headers={"Accept": "text/html"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/xhtml+xml")


def test_namespace_document_negotiates_to_the_schema_for_xml_clients(client):
    resp = client.get("/demo/v1", headers={"Accept": "application/xml"})
    assert resp.status_code == 303
    assert resp.headers["location"] == "/demo/v1.0.0/demo.xsd"


def test_major_line_pins_to_the_latest_release(client):
    resp = client.get("/demo/v1/demo.xsd")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/demo/v1.0.0/demo.xsd"


def test_redirects_stay_relative(client):
    """Absolute redirects would leak the internal http://host:8080 origin to clients."""
    location = client.get("/demo/v1/demo.xsd").headers["location"]
    assert location.startswith("/")


def test_schemas_are_readable_cross_origin(client):
    assert client.get("/demo/v1.0.0/demo.xsd").headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize(
    "path, status",
    [
        ("/", 200), ("/demo", 200), ("/demo/v1", 200), ("/demo/v1.0.0", 200), ("/demo/v1.1.0", 200),
        ("/demo/v1/schematron/2026-07", 200), ("/demo/v1.0.0/demo.xsd", 200),
        ("/model/v1.0.0/model-template.xlsm", 200), ("/demo/v1/demo.xsd", 303),
        ("/demo/v1/schematron/2026-09", 410), ("/demo/v9.9.9", 404),
    ],
)
def test_every_response_carries_the_content_security_policy(client, path, status):
    """The browser's half of #52: prose is rebuilt from an allowlist, and if markup that runs
    ever reaches a page anyway, this policy still refuses to run it. Set at server level, so the
    draft, namespace and rules-subtree locations the routes generate must not displace it: an
    `add_header` in any of them would drop it silently, the way it would drop CORS."""
    resp = client.get(path, headers={"Accept": "text/html"})
    print(f"{path}: {resp.status_code} {resp.headers.get('content-security-policy')!r}")
    assert resp.status_code == status
    assert resp.headers.get("content-security-policy") == (
        "default-src 'self'; script-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def test_a_pdf_is_served_without_the_content_security_policy(client):
    """A PDF runs no script on this origin, and the policy would govern the code a browser's
    own PDF viewer loads into the page, and stop any other site embedding the PDF."""
    resp = client.get("/model/v1.0.0/model-guide.pdf")
    assert resp.status_code == 200
    assert "content-security-policy" not in resp.headers, resp.headers.get("content-security-policy")
    assert resp.headers["access-control-allow-origin"] == "*"


def test_the_site_lock_is_never_served(client):
    assert client.get(f"/{SITE_LOCK_NAME}").status_code == 404


def test_unknown_paths_are_not_found(client):
    assert client.get("/demo/v9.9.9/demo.xsd").status_code == 404


@pytest.mark.parametrize(
    "path",
    [f"/{TEMP_PREFIX}leftover", f"/demo/v1.0.0/{TEMP_PREFIX}leftover"],
    ids=["document-root", "under-a-generated-route"],
)
def test_stranded_temp_files_are_never_served(client, path):
    """A process killed between creating a temp file and renaming it strands a partial copy of
    a published artifact in the document root. The syncer reaps strays on its next run, which
    can be six hours away.

    The second case is the one that matters structurally: the dotfile guard is a regex
    location, nginx tries regex locations in declaration order, and the guard used to be
    declared *after* the generated routes include. Its coverage therefore depended on what
    cairn's route generator happened to emit, which is not a property a guard may have.
    """
    assert client.get(path).status_code == 404


# --- the rules line, whose whole routing depends on nginx's declaration order ----------------

@pytest.mark.parametrize(
    "path",
    ["/demo/v1/schematron/2026-07", "/demo/v1/schematron/2026-07/", "/demo/v1/schematron/2026-07/index.html"],
)
def test_a_rules_revision_page_resolves_without_redirecting(client, path):
    """The trap the pin-to-latest redirect sets. `location ~ "^/demo/v1/(.+)$"` matches these
    and sends them to `/demo/v1.0.0/schematron/...`, which has never existed - so getting this
    wrong produces a 303 to a 404 rather than an error anyone would see in a log."""
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} answered {resp.status_code} -> {resp.headers.get('location')}"
    assert "location" not in resp.headers


def test_a_frozen_rules_file_is_served_immutably_as_xml(client):
    resp = client.get("/demo/v1/schematron/2026-07/demo.sch")
    assert resp.status_code == 200
    assert "immutable" in resp.headers["cache-control"]
    assert resp.headers["content-type"].startswith("application/xml")


@pytest.mark.parametrize(
    "path",
    ["/demo/v1/schematron/2026-07/index.html", "/demo/v1/schematron/2026-07/provenance.json",
     "/demo/v1/schematron/2026-07/SHA256SUMS"],
)
def test_generated_files_beside_the_rules_stay_revalidatable(client, path):
    assert "immutable" not in client.get(path).headers["cache-control"]


def test_the_latest_pointer_redirects_to_the_newest_frozen_revision(client):
    resp = client.get("/demo/v1/schematron/latest/demo.sch")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/demo/v1/schematron/2026-07/demo.sch"


@pytest.mark.parametrize("path", ["/demo/v1/schematron/latest", "/demo/v1/schematron/latest/"])
def test_the_bare_latest_pointer_resolves_to_the_revision_page(client, path):
    """Including the trailing-slash spelling, which no `location =` can match: it goes through
    the subtree rule's rewrite and back out, and a rewrite that did not terminate would loop
    inside nginx rather than answering."""
    resp = client.get(path)
    assert resp.status_code == 303, resp.status_code
    assert resp.headers["location"] == "/demo/v1/schematron/2026-07"


def test_the_latest_pointer_is_never_cached_as_immutable(client):
    """It is the URL documentation is told to cite. Cached for a year it would pin every reader
    to whichever revision was current the day they first asked, with no way to recall it."""
    resp = client.get("/demo/v1/schematron/latest/demo.sch")
    assert "immutable" not in resp.headers["cache-control"]


def test_a_withdrawn_revision_answers_gone_although_its_files_remain(client):
    """Withdrawing does not delete what was published, so the bytes are still in the document
    root. Only the 410 being declared before the serve rule stops them being handed out."""
    assert client.get("/demo/v1/schematron/2026-09/demo.sch").status_code == 410
    assert client.get("/demo/v1/schematron/2026-09").status_code == 410


def test_a_rules_path_with_no_revision_is_not_found_rather_than_redirected(client):
    """It must not fall through to the pin-to-latest rule, which would answer a redirect into a
    version directory that has never held rules."""
    resp = client.get("/demo/v1/schematron")
    assert resp.status_code == 404, resp.headers.get("location")


def test_the_release_track_still_pins_to_latest_around_the_rules(client):
    """The rules locations are declared first, so this is the one that could have been shadowed
    by them rather than the other way round."""
    resp = client.get("/demo/v1/demo.xsd")
    assert resp.status_code == 303
    assert resp.headers["location"] == "/demo/v1.0.0/demo.xsd"


# --- drafts have the shape of a frozen publication and must not be cached like one ----------

@pytest.mark.parametrize(
    "path",
    ["/demo/v1.1.0/demo.xsd", "/demo/v1/schematron/2026-11/demo.sch"],
    ids=["draft-release", "draft-rules-revision"],
)
def test_a_draft_is_never_cached_as_immutable(client, path):
    """The bug this pair exists to hold closed.

    A draft is re-fetched from a branch on every cycle, and nginx decides cacheability from the
    URL alone - where a draft is indistinguishable from a frozen release. Every draft file was
    therefore handed out with `immutable, max-age=31536000`, and a client that has cached one
    never asks again, so the correction a draft exists to allow could never reach it.
    """
    resp = client.get(path)
    assert resp.status_code == 200, resp.status_code
    assert "immutable" not in resp.headers["cache-control"], resp.headers["cache-control"]
    assert "max-age=300" in resp.headers["cache-control"]


@pytest.mark.parametrize(
    "path",
    ["/demo/v1.1.0/demo.xsd", "/demo/v1/schematron/2026-11/demo.sch"],
    ids=["draft-release", "draft-rules-revision"],
)
def test_a_draft_keeps_every_other_header(client, path):
    """The reason the draft rule sets a variable instead of restating `Cache-Control`.

    An `add_header` inside a location replaces the whole inherited set, so writing the cache
    header there would have silently dropped CORS and `nosniff` from exactly these URLs - and
    nothing would have reported it, because the response still arrives.
    """
    resp = client.get(path)
    assert resp.headers["access-control-allow-origin"] == "*"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-type"].startswith("application/xml")


@pytest.mark.parametrize(
    "path", ["/demo/v1.1.0", "/demo/v1.1.0/", "/demo/v1.1.0/index.html"]
)
def test_a_draft_page_resolves_without_redirecting(client, path):
    """Marking a directory mutable takes over content handling for it, so the serving rules
    have to be restated - and a restatement that forgot the trailing-slash rewrite would answer
    a directory URI with a relative redirect to itself."""
    resp = client.get(path)
    assert resp.status_code == 200, f"{path} answered {resp.status_code} -> {resp.headers.get('location')}"
    assert "location" not in resp.headers


@pytest.mark.parametrize(
    "path",
    ["/demo/v1.2.0/demo.xsd", "/demo/v1.3.0/demo.xsd",
     "/demo/v1/schematron/2026-12/demo.sch", "/demo/v1/schematron/2027-01/demo.sch"],
    ids=["release-draft-record", "release-no-record", "rules-draft-record", "rules-no-record"],
)
def test_a_publication_not_yet_frozen_on_disk_is_never_cached_as_immutable(client, path):
    """The manifest saying `published` is not the bytes being frozen.

    The cache rule used to read the manifest alone, so a draft merged as published lost its
    short cache at once. When the publishing sync then failed, the draft's bytes went out at
    the permanent URL marked `immutable` for a year, and every cache that had them kept them
    after the published bytes arrived.
    """
    resp = client.get(path)
    assert resp.status_code == 200, resp.status_code
    assert "immutable" not in resp.headers["cache-control"], resp.headers["cache-control"]
    assert "max-age=300" in resp.headers["cache-control"]
    assert resp.headers["access-control-allow-origin"] == "*"


def test_a_frozen_publication_beside_a_draft_is_still_immutable(client):
    """The other direction: the draft rule must not leak onto its neighbours."""
    assert "immutable" in client.get("/demo/v1.0.0/demo.xsd").headers["cache-control"]
    assert "immutable" in client.get("/demo/v1/schematron/2026-07/demo.sch").headers["cache-control"]


# --- the web entrypoint, when nginx refuses the generated routes --------------------------------

def test_the_web_container_starts_on_its_baked_routes_when_the_volume_is_refused(tmp_path):
    """With `nginx -t` failing on the routes in the volume, the entrypoint exited under `set -e`,
    the container restarted, refused the same file, and exited again: a full outage over one bad
    cycle, although the image carries routes that were good when it was built."""
    site, conf, seed_conf = tmp_path / "site", tmp_path / "conf", tmp_path / "seed-conf"
    for directory in (site, conf, seed_conf):
        directory.mkdir()
    (site / "index.html").write_text("<html><body>registry</body></html>", encoding="utf-8")
    (seed_conf / "cairn-routes.conf").write_text("location = /baked { return 204; }\n", encoding="utf-8")
    broken = "location = /demo/v1 {\n    is a draft: a split comment\n}\n"
    (conf / "cairn-routes.conf").write_text(broken, encoding="utf-8")

    name, port = "cairn-entrypoint-test", _free_port()
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    started = subprocess.run(
        [
            "docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8080",
            "-v", f"{site}:/usr/share/nginx/html",
            "-v", f"{conf}:/etc/nginx/cairn",
            "-v", f"{seed_conf}:/seed-conf:ro",
            "-v", f"{REPO_ROOT / 'deploy' / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
            "-v", f"{REPO_ROOT / 'deploy' / 'mime.types'}:/etc/nginx/mime.types:ro",
            "-v", f"{REPO_ROOT / 'deploy' / 'web-entrypoint.sh'}:/usr/local/bin/web-entrypoint.sh:ro",
            "--entrypoint", "/bin/sh", NGINX_IMAGE, "/usr/local/bin/web-entrypoint.sh",
        ],
        capture_output=True, text=True,
    )
    assert started.returncode == 0, started.stderr
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(50):
            try:
                if httpx.get(f"{url}/healthz", timeout=1.0).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
        print(logs.stdout, logs.stderr)
        assert httpx.get(f"{url}/healthz", timeout=2.0).status_code == 200, "the container never served"
        assert httpx.get(f"{url}/baked", timeout=2.0).status_code == 204, "not serving the baked routes"
        assert "ROUTES REJECTED" in logs.stderr + logs.stdout
        assert (conf / "cairn-routes.conf.rejected").read_text(encoding="utf-8") == broken
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_the_registry_renders_routes_nginx_accepts(tmp_path):
    """The contract fixture is one hand-built standard; this is every manifest in the repo."""
    from cairn.manifest import load_all

    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "cairn-routes.conf").write_text(render_routes(load_all(REPO_ROOT)), encoding="utf-8")
    checked = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "nginx",
         "-v", f"{conf}:/etc/nginx/cairn:ro",
         "-v", f"{REPO_ROOT / 'deploy' / 'nginx.conf'}:/etc/nginx/nginx.conf:ro",
         "-v", f"{REPO_ROOT / 'deploy' / 'mime.types'}:/etc/nginx/mime.types:ro",
         NGINX_IMAGE, "-t"],
        capture_output=True, text=True,
    )
    assert checked.returncode == 0, checked.stderr


# --- a document standard ---------------------------------------------------------------------------

@pytest.mark.parametrize("accept", ["text/html", "application/xml", "*/*"])
def test_a_document_major_line_is_its_latest_release_whatever_is_accepted(client, accept):
    """No namespace, so nothing to negotiate: `/<id>/vN` is the latest release of the line."""
    resp = client.get("/model/v1", headers={"Accept": accept})
    assert resp.status_code == 303 and resp.headers["location"] == "/model/v1.0.0", resp.headers
    assert "accept" not in _vary(resp), "nothing varies, so a cache may share one answer"
    assert client.get(resp.headers["location"]).status_code == 200


def test_a_document_file_under_the_major_line_pins_to_the_latest(client):
    resp = client.get("/model/v1/model-guide.pdf")
    assert resp.status_code == 303 and resp.headers["location"] == "/model/v1.0.0/model-guide.pdf"


@pytest.mark.parametrize(
    ("name", "media_type"),
    [("model-template.xlsm", "application/vnd.ms-excel.sheet.macroEnabled.12"), ("model-guide.pdf", "application/pdf")],
)
def test_a_published_document_file_is_served_as_itself_and_forever(client, name, media_type):
    """A macro-enabled workbook must not be sniffed into something a browser runs, and like any
    frozen file it may be cached for good."""
    resp = client.get(f"/model/v1.0.0/{name}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == media_type
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert "immutable" in resp.headers["cache-control"]
