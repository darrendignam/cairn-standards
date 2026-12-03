import json
import re
import shutil
from pathlib import Path

import pytest
from fakes import workspace

from cairn.config import RESERVED_IDS, find_root
from cairn.manifest import (
    Kind,
    Lifecycle,
    ManifestError,
    compare_to_baseline,
    load_all,
    load_standard,
)
from cairn.util import is_dated_revision, is_semver, is_standard_id, media_type_for, semver_key

ROOT = find_root(Path(__file__).resolve().parent)


def test_seeded_manifests_all_valid():
    standards = load_all(ROOT)
    ids = {s.id for s in standards}
    assert {"eaf", "ead", "eac"} <= ids
    eaf = next(s for s in standards if s.id == "eaf")
    assert eaf.namespace_for(1) == "https://standards.openpreservation.org/eaf/v1"
    assert eaf.release("1.0.0") is not None

    charm = next(s for s in standards if s.id == "charm")
    assert charm.kind is Kind.DOCUMENT and charm.namespace_for(1) is None
    assert {a.role for a in charm.release("1.0.0").artifacts} <= {"documentation", "other"}


def test_util_helpers():
    assert semver_key("1.10.2") == (1, 10, 2)
    assert media_type_for("eaf.xsd") == "application/xml"
    assert media_type_for("thing.pdf") == "application/pdf"


def _write_manifest(tmp_path: Path, body: str) -> Path:
    workspace(tmp_path, {"demo": body})
    return tmp_path / "standards" / "demo"


VALID = """
id: demo
title: Demo
summary: A demo standard.
steward: { org: Someone }
source: { type: github, repo: owner/repo, ref: main }
major_lines: [ { major: 1, latest: 1.0.0 } ]
releases:
  - version: 1.0.0
    lifecycle: published
    ref: v1.0.0
    artifacts:
      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }
"""


def test_valid_manifest_loads(tmp_path):
    d = _write_manifest(tmp_path, VALID)
    std = load_standard(d, root=tmp_path)
    assert std.id == "demo"


def test_bad_id_rejected(tmp_path):
    d = _write_manifest(tmp_path, VALID.replace("id: demo", "id: Demo_Bad"))
    with pytest.raises(ManifestError):
        load_standard(d, root=tmp_path)


def test_latest_must_exist(tmp_path):
    d = _write_manifest(tmp_path, VALID.replace("latest: 1.0.0", "latest: 9.9.9"))
    with pytest.raises(ManifestError, match="no matching release"):
        load_standard(d, root=tmp_path)


def test_missing_locator_rejected(tmp_path):
    # from: repo without a path
    broken = VALID.replace("{ name: demo.xsd, role: schema, from: repo, path: demo.xsd }",
                           "{ name: demo.xsd, role: schema, from: repo }")
    d = _write_manifest(tmp_path, broken)
    with pytest.raises(ManifestError):
        load_standard(d, root=tmp_path)


# --- write-once checks against a baseline (what CI runs on a pull request) ---

def _workspace(tmp_path: Path, name: str, body: str) -> Path:
    """A standalone workspace root, so two revisions of a manifest can be compared."""
    return workspace(tmp_path / name, {"demo": body})


PUBLISHED = VALID.replace(
    "      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }",
    "      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }\n"
    "      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }",
)


def test_baseline_accepts_an_unchanged_manifest(tmp_path):
    before = load_all(_workspace(tmp_path, "before", PUBLISHED))
    after = load_all(_workspace(tmp_path, "after", PUBLISHED))
    assert compare_to_baseline(after, before) == []


def test_baseline_rejects_removing_a_published_artifact(tmp_path):
    """This is the failure that previously merged green and broke the deployment instead."""
    before = load_all(_workspace(tmp_path, "before", PUBLISHED))
    after = load_all(_workspace(tmp_path, "after", PUBLISHED.replace(
        "      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }\n", "")))
    errors = compare_to_baseline(after, before)
    assert len(errors) == 1
    assert "demo.sch" in errors[0]


def test_baseline_rejects_repointing_a_published_ref(tmp_path):
    """One ref change repoints every artifact that inherits it, reported as a single error."""
    before = load_all(_workspace(tmp_path, "before", PUBLISHED))
    after = load_all(_workspace(tmp_path, "after", PUBLISHED.replace("ref: v1.0.0", "ref: v1.0.1")))
    errors = compare_to_baseline(after, before)
    assert len(errors) == 1, errors
    assert "source repointed" in errors[0]
    assert "demo.xsd" in errors[0] and "demo.sch" in errors[0]


def test_baseline_rejects_repointing_one_artifact_path(tmp_path):
    """Same URL, different upstream file. The release block itself is untouched."""
    before = load_all(_workspace(tmp_path, "before", PUBLISHED))
    after = load_all(
        _workspace(tmp_path, "after", PUBLISHED.replace("path: demo.sch }", "path: rules/demo.sch }"))
    )
    errors = compare_to_baseline(after, before)
    assert len(errors) == 1, errors
    assert "demo.sch" in errors[0] and "demo.xsd" not in errors[0]


def test_a_published_release_cannot_inherit_its_ref(tmp_path):
    """A release with no ref of its own inherits source.ref, so moving source.ref repoints the
    bytes without the release block changing at all. That was caught by comparing resolved
    locators rather than literal fields; it is now unreachable, because a published release has
    to pin its own ref and the schema refuses one that does not. Asserted here so that relaxing
    the schema cannot quietly restore the hole."""
    inheriting = PUBLISHED.replace("    lifecycle: published\n    ref: v1.0.0", "    lifecycle: published")
    with pytest.raises(ManifestError, match="'ref' is a required property"):
        load_all(_workspace(tmp_path, "before_inh", inheriting))


def test_baseline_rejects_repointing_an_inherited_ref(tmp_path):
    """A release with no `ref` of its own inherits `source.ref`, so moving that repoints the
    bytes without the release block changing at all. compare_to_baseline compares resolved
    locators rather than literal fields, which is the only reason this is caught.

    Exercised through a draft, because a published release must pin its own ref. Written with
    an explicit release-level ref for a while, which quietly stopped covering
    `artifact_locator`'s `art.ref or rel.ref or std.source.ref` fallback: had the fallback
    regressed to ignore `source.ref` entirely, that version still passed.
    """
    inheriting = PUBLISHED.replace("    lifecycle: published\n    ref: v1.0.0", "    lifecycle: draft")
    before = load_all(_workspace(tmp_path, "before_inh", inheriting))
    # Published in the baseline, so the write-once comparison applies; the manifest under test
    # keeps it published and moves only the standard-level ref it inherits from.
    for std in before:
        for rel in std.releases:
            rel.lifecycle = Lifecycle.PUBLISHED
    after = load_all(_workspace(tmp_path, "after_inh", inheriting.replace("ref: main", "ref: moved")))
    for std in after:
        for rel in std.releases:
            rel.lifecycle = Lifecycle.PUBLISHED

    errors = compare_to_baseline(after, before)

    assert len(errors) == 1, errors
    assert "'main' -> 'moved'" in errors[0]


def test_baseline_rejects_unfreezing_a_published_release(tmp_path):
    """Reverting stable to draft would let later syncs overwrite published bytes in place."""
    before = load_all(_workspace(tmp_path, "before_uf", PUBLISHED))
    after = load_all(_workspace(tmp_path, "after_uf", PUBLISHED.replace("lifecycle: published", "lifecycle: draft")))
    errors = compare_to_baseline(after, before)
    assert any("un-freezes" in e for e in errors), errors


def test_baseline_rejects_deleting_a_published_release(tmp_path):
    before = load_all(_workspace(tmp_path, "before", PUBLISHED))
    replacement = PUBLISHED.replace("version: 1.0.0\n    lifecycle: published", "version: 2.0.0\n    lifecycle: published")
    replacement = replacement.replace("major: 1, latest: 1.0.0", "major: 2, latest: 2.0.0")
    after = load_all(_workspace(tmp_path, "after", replacement))
    errors = compare_to_baseline(after, before)
    assert any("is now gone" in e for e in errors)


def test_baseline_allows_a_draft_to_change_freely(tmp_path):
    """A draft is explicitly not a published promise, so artifact churn is fine."""
    draft = PUBLISHED.replace("lifecycle: published", "lifecycle: draft")
    before = load_all(_workspace(tmp_path, "before", draft))
    after = load_all(_workspace(tmp_path, "after", draft.replace(
        "      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }\n", "")))
    assert compare_to_baseline(after, before) == []


def test_baseline_rejects_deleting_a_whole_published_standard(tmp_path):
    """The cheapest possible edit, and the one the gate most needs to stop.

    compare_to_baseline was driven from the current set, so a standard that no longer exists
    was never visited and the check passed clean while every URL under it went away.
    """
    before = load_all(_workspace(tmp_path, "before_del", PUBLISHED))
    empty = _workspace(tmp_path, "after_del", PUBLISHED)
    shutil.rmtree(empty / "standards" / "demo")

    errors = compare_to_baseline(load_all(empty), before)
    assert len(errors) == 1, errors
    assert "whole standard was removed" in errors[0] and "1.0.0" in errors[0]


def test_baseline_allows_deleting_a_standard_that_was_only_draft(tmp_path):
    """Nothing was ever published, so there is no promise to break."""
    draft = PUBLISHED.replace("lifecycle: published", "lifecycle: draft")
    before = load_all(_workspace(tmp_path, "before_dd", draft))
    empty = _workspace(tmp_path, "after_dd", draft)
    shutil.rmtree(empty / "standards" / "demo")
    assert compare_to_baseline(load_all(empty), before) == []


def test_missing_schema_gives_a_clear_error_not_a_traceback(tmp_path):
    """find_root falls back to its argument, so a mistyped --baseline path arrives here."""
    with pytest.raises(ManifestError, match="Is this a Cairn workspace"):
        load_all(tmp_path / "nowhere")


def test_removed_standard_lists_versions_in_semver_order(tmp_path):
    """Sorted as text, v10.0.0 lands between v1.0.0 and v2.0.0. semver_key was already
    imported in this module and every other ordering in the codebase uses it."""
    artifacts = "    artifacts:\n      - { name: demo.xsd, role: schema, from: repo, path: demo.xsd }\n"
    body = (
        "id: demo\n"
        "title: Demo\n"
        "summary: A demo standard.\n"
        "steward: { org: Someone }\n"
        "source: { type: github, repo: owner/repo, ref: main }\n"
        "major_lines: [ { major: 1, latest: 1.0.0 }, { major: 2, latest: 2.0.0 }, "
        "{ major: 10, latest: 10.0.0 } ]\n"
        "releases:\n"
        + "".join(f"  - version: {v}\n    lifecycle: published\n    ref: v{v}\n{artifacts}" for v in ("1.0.0", "2.0.0", "10.0.0"))
    )
    baseline = load_all(_workspace(tmp_path, "before", body))

    errors = compare_to_baseline([], baseline)

    assert len(errors) == 1, errors
    assert "v1.0.0, v2.0.0, v10.0.0" in errors[0]


def test_a_manifest_that_is_not_utf8_is_a_named_error(tmp_path):
    """UnicodeDecodeError is a ValueError, so it slipped past the YAMLError guard and reached
    the top level as a traceback rather than a message naming the file."""
    d = _write_manifest(tmp_path, VALID)
    (d / "standard.yaml").write_bytes(b"\xff\xfe id: demo\n")

    with pytest.raises(ManifestError, match="cannot be read"):
        load_standard(d, root=tmp_path)


def test_a_schema_that_is_not_utf8_is_a_named_error(tmp_path):
    """Same class, one file away: the schema is read the same way and was guarded by nothing."""
    d = _write_manifest(tmp_path, VALID)
    (tmp_path / "schemas" / "standard.schema.json").write_bytes(b"\xff\xfe{}")

    with pytest.raises(ManifestError, match="manifest schema"):
        load_standard(d, root=tmp_path)


def test_baseline_rejects_adding_an_artifact_to_a_published_release(tmp_path):
    """What a version publishes is fixed once it is published, in both directions.

    The syncer depends on this gate: an artifact with no record and no file on a published
    release is read as one the volume lost, not one the manifest gained. Without the gate the
    edit merged green and then failed that standard on every cycle with UNVERIFIABLE PUBLISHED
    FILE, telling the operator to restore a file that had never existed.
    """
    before = load_all(_workspace(tmp_path, "before_add", PUBLISHED))
    grown = PUBLISHED.replace(
        "      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }",
        "      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }\n"
        "      - { name: extra.txt, role: documentation, from: repo, path: extra.txt }",
    )
    after = load_all(_workspace(tmp_path, "after_add", grown))

    errors = compare_to_baseline(after, before)

    assert len(errors) == 1, errors
    assert "extra.txt" in errors[0] and "added to a published release" in errors[0]


def test_an_artifact_may_not_be_named_after_a_file_cairn_generates(tmp_path):
    """The sync would write the artifact and then overwrite that same path with its own
    metadata, so SHA256SUMS records a checksum for a file holding the provenance document and
    `sha256sum -c` fails permanently. On a published release the restore then leaves non-JSON
    in provenance.json, which the next cycle refuses as unreadable."""
    for name in ("provenance.json", "SHA256SUMS", "index.html"):
        body = VALID.replace("name: demo.xsd", f"name: {name}")
        d = _write_manifest(tmp_path / name, body)
        with pytest.raises(ManifestError, match="cairn generates"):
            load_standard(d, root=tmp_path / name)


def test_a_baseline_from_before_a_schema_change_fails_legibly(tmp_path):
    """The baseline worktree carries its own schema, so a manifest from another revision passes
    the validator sitting beside it and then meets model code expecting a different shape.

    That produced a bare KeyError: a traceback with no marker, no file name and no hint that
    the cause was a cross-revision comparison rather than a broken manifest. CI runs exactly
    this on every pull request.
    """
    old_shape = VALID.replace("lifecycle: published", "status: stable")
    d = _write_manifest(tmp_path, old_shape)
    # The workspace schema is replaced with one that accepts the old shape, which is what a
    # baseline checkout of an earlier revision amounts to.
    schema = json.loads((tmp_path / "schemas" / "standard.schema.json").read_text())
    release = schema["$defs"]["release"]
    release["required"] = ["version", "status", "artifacts"]
    release["properties"]["status"] = {"type": "string"}
    del release["if"], release["then"]
    (tmp_path / "schemas" / "standard.schema.json").write_text(json.dumps(schema))

    with pytest.raises(ManifestError, match="predates a schema change"):
        load_standard(d, root=tmp_path)


# --- manifests that validate must produce routes nginx accepts ------------------------------

RULES_REVISION = """
rules:
  - revision: "2026-07"
    applies_to: 1
    tested_against: 1.0.0
    minimum_version: 1.0.0
    lifecycle: draft
    ref: main
    artifacts:
      - { name: demo.sch, role: schematron, from: repo, path: demo.sch }
"""


@pytest.mark.parametrize(
    "field, original",
    [
        ("version", "  - version: 1.0.0"),
        ("latest", "latest: 1.0.0"),
        ("tested_against", "tested_against: 1.0.0"),
        ("minimum_version", "minimum_version: 1.0.0"),
    ],
)
def test_a_version_with_a_trailing_newline_is_refused(tmp_path, field, original):
    """The schema's `$` matches before a final newline, so `1.0.0\\n` validated. A version is
    written into comments in the generated routes file, where the newline split one and left
    a bare line nginx refused: the reload kept the old config, and the next restart failed."""
    body = VALID + RULES_REVISION
    assert body.count(original) == 1, original
    broken = body.replace(original, original.replace("1.0.0", '"1.0.0\\n"'))
    with pytest.raises(ManifestError, match="is not a version of the form X.Y.Z") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


def test_a_duplicate_major_line_is_refused(tmp_path):
    broken = VALID.replace(
        "major_lines: [ { major: 1, latest: 1.0.0 } ]",
        "major_lines: [ { major: 1, latest: 1.0.0 }, { major: 1, latest: 1.0.0 } ]",
    )
    with pytest.raises(ManifestError, match="duplicate major_lines entries: v1") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


@pytest.mark.parametrize("reserved", sorted(RESERVED_IDS))
def test_an_id_the_site_already_uses_is_refused(tmp_path, reserved):
    root = workspace(tmp_path / "ws", {reserved: VALID.replace("id: demo", f"id: {reserved}")})
    with pytest.raises(ManifestError, match=f"id '{reserved}' is reserved") as caught:
        load_all(root)
    print(caught.value)


def test_load_standard_refuses_an_id_with_a_trailing_newline(tmp_path):
    """The schema's `$` matches before a final newline, so `id: "ab\\n"` in a folder of the same
    name validated: the folder check agreed, and nothing else looked at the id. It is written into
    every nginx location for the standard, so the routes split across lines, `nginx -t` refused
    the file, and routing froze for the whole registry. Only the strict re-check refuses it."""
    root = workspace(tmp_path / "ws", {"ab\n": VALID.replace("id: demo", 'id: "ab\\n"')})
    with pytest.raises(ManifestError, match="lowercase ASCII letters") as caught:
        load_standard(root / "standards" / "ab\n", root=root)
    print(caught.value)


@pytest.mark.parametrize("value", ["ab", "eaf", "charm", "a-b", "x1", "0a", "a" * 40])
def test_an_ordinary_standard_id_is_accepted(value):
    assert is_standard_id(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "a",              # the schema's minLength
        "a" * 41,         # and its maxLength
        "ab\n",           # `$` matches before a trailing newline; `\Z` does not
        "-ab",
        "ab-",
        "Ab",
        "a_b",
        "a b",
        "a/b",
        "ëad",
        "ｅａｄ",          # fullwidth letters
    ],
    ids=repr,
)
def test_anything_else_is_refused_as_a_standard_id(value):
    """One predicate for the manifest gate and the document-root scan, so a folder the scan would
    route as a dropped standard is exactly a folder a manifest could have created."""
    assert not is_standard_id(value)


def test_every_exact_top_level_nginx_location_is_a_reserved_id():
    """deploy/nginx.conf cannot import RESERVED_IDS, so it is pinned to it from here. A new
    `location = /status` there, with no matching entry, would let a standard called `status`
    emit a duplicate and take the web container down on its next restart."""
    conf = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    exact = set(re.findall(r"location\s+=\s+/([A-Za-z0-9_-]+)\s*\{", conf))
    assert exact, "found no exact top-level locations; the pattern no longer matches nginx.conf"
    assert exact <= RESERVED_IDS, f"not reserved: {sorted(exact - RESERVED_IDS)}"


def test_a_newline_in_version_and_latest_together_is_refused(tmp_path):
    """The reproduction from the review. Either field alone already failed a consistency check
    by accident, since `1.0.0\\n` matches no release; both together agree with each other and
    validated, and only the strict re-check refuses them."""
    broken = VALID.replace("  - version: 1.0.0", '  - version: "1.0.0\\n"').replace(
        "latest: 1.0.0", 'latest: "1.0.0\\n"'
    )
    with pytest.raises(ManifestError, match="is not a version of the form X.Y.Z") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


# Digits Python's `\d` and `int()` accept, and a URL segment should not carry.
ARABIC_INDIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
FULLWIDTH = str.maketrans("0123456789", "０１２３４５６７８９")


@pytest.mark.parametrize("digits", [ARABIC_INDIC, FULLWIDTH], ids=["arabic-indic", "fullwidth"])
def test_a_version_in_non_ascii_digits_is_refused(tmp_path, digits):
    """`\\d` without re.ASCII is any Unicode digit, and `int()` parses them, so a version and
    its major line's `latest` written as `١.٠.٠` agreed with each other, passed every check,
    and sorted as 1.0.0 while being served under a segment nobody could type."""
    foreign = "1.0.0".translate(digits)
    broken = VALID.replace("  - version: 1.0.0", f'  - version: "{foreign}"').replace(
        "latest: 1.0.0", f'latest: "{foreign}"'
    )
    with pytest.raises(ManifestError, match="is not a version of the form X.Y.Z") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


@pytest.mark.parametrize("digits", [ARABIC_INDIC, FULLWIDTH], ids=["arabic-indic", "fullwidth"])
def test_a_rules_revision_in_non_ascii_digits_is_refused(tmp_path, digits):
    """strptime reads Unicode digits too, so `٢٠٢٦-07` was a real calendar date to every check
    and sorted above every ASCII revision. Published, it held `/<id>/v1/schematron/latest` for
    good: a published revision can never leave the manifest."""
    foreign = "2026".translate(digits) + "-07"
    broken = VALID + RULES_REVISION.replace('revision: "2026-07"', f'revision: "{foreign}"')
    with pytest.raises(ManifestError, match="is not a calendar date") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


@pytest.mark.parametrize("digits", [ARABIC_INDIC, FULLWIDTH], ids=["arabic-indic", "fullwidth"])
def test_the_version_and_revision_predicates_take_ascii_digits_only(digits):
    """document_root asks the same two predicates whether a directory on disk is a publication,
    so this also keeps such a directory out of the routes the scan generates."""
    assert is_semver("1.10.2") and is_dated_revision("2026-07-31")
    assert not is_semver("1.10.2".translate(digits))
    assert not is_dated_revision("2026-07-31".translate(digits))
    assert not is_dated_revision("2026".translate(digits) + "-07")


def test_a_media_type_override_is_refused(tmp_path):
    """It changed what Cairn recorded but never what nginx served, so provenance could state a
    Content-Type the URL does not answer with. The type now follows the extension, everywhere."""
    broken = VALID.replace("path: demo.xsd }", "path: demo.xsd, media_type: text/plain }")
    with pytest.raises(ManifestError, match="media_type") as caught:
        load_all(_workspace(tmp_path, "ws", broken))
    print(caught.value)


# --- the schema on a pull request is the pull request's own ---------------------------------------

# Accepts any mapping. It is what a pull request that deleted every rule from
# schemas/standard.schema.json would bring with it, and the base branch's Cairn reads the schema
# from the pull request's checkout.
RULELESS_SCHEMA = '{"type": "object"}'

PUBLISHED_RULES = RULES_REVISION.replace("lifecycle: draft\n    ref: main\n", "lifecycle: published\n    ref: rules-1\n")

# name: (folder, manifest, what the code says). Each manifest is one the shipped schema refuses, or
# one it lets through by accident; every message is one only _semantic_checks produces.
SCHEMA_ONLY_RULES = {
    "published release without a ref": ("demo", VALID.replace("    ref: v1.0.0\n", ""), "has no ref of its own"),
    "published rules revision without a ref": (
        "demo", VALID + PUBLISHED_RULES.replace("    ref: rules-1\n", ""), "has no ref of its own",
    ),
    "id with capitals": ("Demo", VALID.replace("id: demo", "id: Demo"), "lowercase ASCII letters"),
    "id with an underscore": ("de_mo", VALID.replace("id: demo", "id: de_mo"), "lowercase ASCII letters"),
    "one-letter id": ("d", VALID.replace("id: demo", "id: d"), "lowercase ASCII letters"),
    "version with a suffix": (
        "demo",
        VALID.replace("version: 1.0.0", "version: 1.0.0-rc1").replace("latest: 1.0.0", "latest: 1.0.0-rc1"),
        "is not a version of the form X.Y.Z",
    ),
    "revision named latest": (
        "demo", VALID + RULES_REVISION.replace('revision: "2026-07"', "revision: latest"), "is not a calendar date",
    ),
    "major line as a decimal": ("demo", VALID.replace("major: 1,", "major: 1.0,"), "is not a whole number"),
    "applies_to as a bool": (
        "demo", VALID + RULES_REVISION.replace("applies_to: 1", "applies_to: true"), "is not a whole number",
    ),
    "repo that leaves github.io": (
        "demo", VALID.replace("repo: owner/repo,", 'repo: "evil.example#/x",'), "another host",
    ),
    "javascript homepage": (
        "demo",
        VALID.replace("steward: { org: Someone }", 'steward: { org: Someone, homepage: "javascript:alert(1)" }'),
        "is not an absolute http",
    ),
    "file url artifact": (
        "demo",
        VALID.replace("from: repo, path: demo.xsd }", 'from: url, url: "file:///etc/passwd" }'),
        "is not an absolute http",
    ),
    "artifact name that walks out": ("demo", VALID.replace("name: demo.xsd", 'name: "../demo.xsd"'), "bare filename"),
}


@pytest.mark.parametrize("case", SCHEMA_ONLY_RULES)
def test_a_rule_the_gate_relies_on_holds_with_the_schema_emptied(tmp_path, case):
    """The base branch's Cairn ran its own code over the pull request's checkout, schema
    included, so a rule that lived only in the schema was the pull request's to delete. One
    publishing a release with no `ref` was refused against the base schema and passed once it
    also removed the if/then. Every rule that decides freezing, routing or safety is enforced
    in code now; this holds each one with a schema that enforces nothing at all."""
    folder, body, refusal = SCHEMA_ONLY_RULES[case]
    root = workspace(tmp_path / "ws", {folder: body})
    (root / "schemas" / "standard.schema.json").write_text(RULELESS_SCHEMA, encoding="utf-8")
    with pytest.raises(ManifestError, match=refusal) as caught:
        load_all(root)
    print(f"{case}:\n{caught.value}")
    assert "consistency checks failed" in str(caught.value), "refused by the schema, not the code"


def test_the_ruleless_schema_lets_a_valid_manifest_through(tmp_path):
    """Without this, every case above could pass because the emptied schema broke loading."""
    root = workspace(tmp_path / "ws", {"demo": VALID + PUBLISHED_RULES})
    (root / "schemas" / "standard.schema.json").write_text(RULELESS_SCHEMA, encoding="utf-8")
    assert [s.id for s in load_all(root)] == ["demo"]


def test_a_major_line_written_as_a_decimal_is_refused(tmp_path):
    """JSON Schema counts `1.0` as an integer, so the shipped schema accepts it, and Python
    compares it equal to 1, so every cross-reference agreed. The routes were then generated for
    `/demo/v1.0`, and `/demo/v1`, the namespace URI every instance document declares, went
    unrouted."""
    with pytest.raises(ManifestError, match="is not a whole number") as caught:
        load_all(_workspace(tmp_path, "ws", VALID.replace("major: 1,", "major: 1.0,")))
    print(caught.value)
