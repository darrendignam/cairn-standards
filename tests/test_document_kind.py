"""`kind: document`: a standard of files read by people, with no XML vocabulary behind it.

CHARM (a risk model published as reports and a spreadsheet) is the first. For a schema the
major-line URL `/<id>/vN` is a namespace URI that instance documents declare; for a document
nothing declares it, so it carries no namespace, no RDDL and no XML roles.
"""

from __future__ import annotations

import json

import pytest
from fakes import workspace

from cairn.cli import main
from cairn.config import site_dir
from cairn.manifest import SCHEMA_ROLES, Kind, ManifestError, compare_to_baseline, load_all
from cairn.nginx import render_routes

DOCUMENT = """
id: model
title: A Model
summary: A model published as reports and a workbook.
kind: document
steward: { org: Someone }
source: { type: github, repo: owner/model, ref: main }
major_lines: [ { major: 1, latest: 1.0.0 } ]
releases:
  - version: 1.0.0
    lifecycle: {lifecycle}
    ref: {ref}
    artifacts:
      - { name: model-guide.pdf, role: documentation, from: repo, path: guide.pdf }
      - { name: model-template.xlsm, role: other, from: repo, path: template.xlsm }
"""


def _document(lifecycle: str = "published", ref: str = "v1.0.0") -> str:
    return DOCUMENT.replace("{lifecycle}", lifecycle).replace("{ref}", ref)


def _load(tmp_path, body: str, name: str = "ws"):
    return load_all(workspace(tmp_path / name, {"model": body}))


def _refused(tmp_path, body: str) -> str:
    with pytest.raises(ManifestError) as refused:
        _load(tmp_path, body)
    print(refused.value)
    return str(refused.value)


def test_a_document_standard_loads_with_no_namespace(tmp_path):
    (std,) = _load(tmp_path, _document())

    assert std.kind is Kind.DOCUMENT
    assert not std.has_namespace
    assert std.namespace_for(1) is None


def test_kind_defaults_to_schema_so_existing_manifests_are_unchanged():
    """None of the schema manifests says `kind`, and each keeps the namespace it had."""
    from cairn.config import find_root
    from pathlib import Path

    hosted = {std.id: std for std in load_all(find_root(Path(__file__).resolve().parent))}
    for standard_id in ("eac", "ead", "eaf"):
        std = hosted[standard_id]
        assert std.kind is Kind.SCHEMA, standard_id
        assert std.namespace_for(std.major_lines[0].major) == f"https://standards.openpreservation.org/{standard_id}/v{std.major_lines[0].major}"


def test_an_unknown_kind_is_refused_by_the_schema(tmp_path):
    message = _refused(tmp_path, _document().replace("kind: document", "kind: dataset"))
    assert "dataset" in message


def test_a_document_standard_may_not_declare_a_namespace(tmp_path):
    body = _document().replace("{ major: 1, latest: 1.0.0 }", "{ major: 1, latest: 1.0.0, namespace: 'urn:x' }")
    assert "major_line v1: a document standard has no namespace" in _refused(tmp_path, body)


def test_a_document_standard_may_not_publish_validation_rules(tmp_path):
    body = _document() + """
rules:
  - revision: 2026-01
    applies_to: 1
    lifecycle: draft
    artifacts:
      - { name: model.sch, role: schematron, from: repo, path: model.sch }
"""
    assert "a document standard has no schema for validation rules" in _refused(tmp_path, body)


@pytest.mark.parametrize("role", sorted(SCHEMA_ROLES))
def test_a_document_standard_may_not_use_an_xml_role(tmp_path, role):
    body = _document().replace("role: documentation", f"role: {role}")
    message = _refused(tmp_path, body)
    assert f"model-guide.pdf has role '{role}', which only a schema standard can use" in message


def test_the_kind_of_a_published_standard_cannot_change(tmp_path):
    """Every citation of /<id>/vN was made under one meaning: a namespace document, or the
    latest release."""
    before = _load(tmp_path, _document(), "before")
    after = _load(tmp_path, _document().replace("kind: document\n", ""), "after")

    errors = compare_to_baseline(after, before)
    print(errors)

    assert any("kind changed from 'document' to 'schema'" in e for e in errors), errors


def test_the_kind_of_a_standard_in_draft_may_still_change(tmp_path):
    draft = _document(lifecycle="draft", ref="main")
    before = _load(tmp_path, draft, "before")
    after = _load(tmp_path, draft.replace("kind: document\n", ""), "after")

    assert compare_to_baseline(after, before) == []


# --- how a document standard is served ------------------------------------------------------------

def _built(tmp_path):
    """Render a document standard into the workspace's site, with no sync: nothing here fetches."""
    root = workspace(tmp_path / "ws", {"model": _document()})
    assert main(["build", "--root", str(root)]) == 0
    return root, site_dir(root)


def test_its_major_line_redirects_to_the_latest_release(tmp_path):
    (std,) = _load(tmp_path, _document())
    routes = render_routes([std])
    print(routes)

    assert "location = /model/v1 { return 303 /model/v1.0.0; }" in routes
    assert "_ns" not in routes and "cairn_vary" not in routes, "a document has no namespace to negotiate"
    assert 'location ~ "^/model/v1/(?<cairn_rest>.+)$" { return 303 /model/v1.0.0/$cairn_rest; }' in routes


def test_it_renders_no_namespace_document_and_no_namespace_anywhere(tmp_path):
    root, site = _built(tmp_path)

    assert not (site / "model" / "_ns").exists()
    standard_page = (site / "model" / "index.html").read_text(encoding="utf-8")
    release_page = (site / "model" / "v1.0.0" / "index.html").read_text(encoding="utf-8")
    for page in (standard_page, release_page):
        assert "Namespace" not in page and "RDDL" not in page
    assert "redirects to the newest v1.x.y" in standard_page


def test_the_catalog_says_what_kind_it_is_and_claims_no_namespace(tmp_path):
    _, site = _built(tmp_path)
    (entry,) = json.loads((site / "catalog.json").read_text(encoding="utf-8"))["standards"]

    assert entry["kind"] == "document"
    assert all("namespace" not in line for line in entry["major_lines"]), entry["major_lines"]


def test_the_sitemap_lists_the_release_but_not_the_redirect(tmp_path):
    _, site = _built(tmp_path)
    sitemap = (site / "sitemap.xml").read_text(encoding="utf-8")

    assert "/model/v1.0.0</loc>" in sitemap
    assert "/model/v1</loc>" not in sitemap
