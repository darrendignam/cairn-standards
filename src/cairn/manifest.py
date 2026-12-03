"""Load, validate, and model standard manifests (standards/<id>/standard.yaml)."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from collections.abc import Callable
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from . import BASE_URL
from .config import GENERATED_NAMES, RESERVED_IDS, RULES_SEGMENT, schema_path, standards_dir
from .util import (
    DecodeError,
    is_dated_revision,
    is_safe_artifact_name,
    is_semver,
    is_standard_id,
    media_type_for,
    read_text,
    semver_key,
)


class ManifestError(Exception):
    """Raised when a manifest is structurally or semantically invalid."""


class Lifecycle(StrEnum):
    """Whether a release's bytes may still change.

    This carries the write-once promise, and it is the only field that does. It moves in one
    direction only, draft -> published, and `compare_to_baseline` refuses the reverse, so
    "has this version ever been published?" is answerable from the manifest alone and cannot
    be laundered by any sequence of edits.

    It replaced a six-value `status` enum that conflated this question with "does the URL
    answer 200?". `withdrawn` was the value that was neither mutable nor served, so every
    predicate written as "is it mutable?" or "is it served?" got it wrong, and a release
    routed stable -> withdrawn -> draft came back mutable with published bytes still on disk.
    Two orthogonal facts in one enum is what made that reachable; they are separate fields now.
    """

    DRAFT = "draft"
    PUBLISHED = "published"


class Kind(StrEnum):
    """What a standard publishes, which decides what its major-line URL `/<id>/vN` is.

    For a schema it is the namespace URI the instance documents declare, so it has to answer
    with a namespace document (RDDL) and negotiate to the schema. A document standard (a report,
    a model, a template) has no XML vocabulary and nothing declares that URL, so there it is
    simply the latest release of the line.
    """

    SCHEMA = "schema"
    DOCUMENT = "document"


# Roles that describe part of an XML vocabulary. A document standard has none for them to be
# part of, and each would put an RDDL nature on a namespace document that does not exist.
SCHEMA_ROLES = frozenset({"schema", "relaxng", "nvdl", "schematron", "taglibrary-html", "taglibrary-pdf"})


# --------------------------------------------------------------------------- models


@dataclass
class Artifact:
    name: str
    role: str
    from_: str
    path: str | None = None
    ref: str | None = None
    repo: str | None = None
    asset: str | None = None
    release_tag: str | None = None
    url: str | None = None
    title: str | None = None

    def content_type(self) -> str:
        return media_type_for(self.name)


@dataclass(kw_only=True)
class Publication:
    """Anything cairn replicates as one write-once unit: a release, or a rules revision.

    The two differ in what names them and where their bytes are served, and in nothing else.
    Both hold artifacts, both cross draft -> published exactly once, both can be withdrawn
    without being un-published, and both wear the same badge. So the syncer, the write-once
    gate and the render all work on this type, and a rules revision inherits every guard that
    was written for a release rather than getting a second, thinner copy of them. Every bug
    those guards exist for is reachable here too: the rules line is write-once for the same
    reason and by the same mechanism.

    The fields live here rather than being restated by each subclass, and `kw_only` is what
    makes that possible: keyword-only fields are lifted out of the positional order, so a
    subclass can still lead with the one field that names it - `version`, `revision` - without
    inheriting a fixed position for `lifecycle`. Restated, they were declarations a subclass
    could simply forget, and every property below would then fail at runtime rather than at
    class definition.
    """

    lifecycle: Lifecycle
    artifacts: list[Artifact]
    served: bool = True
    maturity: str | None = None
    ref: str | None = None
    released: str | None = None
    notes: str | None = None

    @property
    def slug(self) -> str:
        """Path under ``/<id>/`` holding these bytes, and the name every log line uses.

        One string rather than a path plus a label, because the two must not be able to
        disagree: an operator reads a marker naming a unit and then goes looking for the
        directory it names.
        """
        raise NotImplementedError

    @property
    def noun(self) -> str:
        """What to call this in an operator-facing sentence."""
        raise NotImplementedError

    def record_identity(self) -> dict[str, object]:
        """The fields naming this unit in its provenance record.

        Kept on the model so the syncer writes both shapes without asking what it is holding.
        """
        raise NotImplementedError

    @property
    def content_name(self) -> str:
        """Filename of the optional prose beside the manifest, under ``content/``.

        Flat rather than mirroring `slug`, which has slashes in it for a rules revision and
        would otherwise ask an author to nest directories to write one paragraph.
        """
        raise NotImplementedError

    @property
    def order_key(self) -> tuple:
        """Sort order across a mixed list of releases and rules revisions.

        The leading discriminator keeps the two kinds apart, so nothing ever compares a semver
        triple against a dated label. Within the releases it is semver: sorted as text,
        v10.0.0 lands between v1.0.0 and v2.0.0, which is a mis-ordering a reader takes as a
        statement about which version is newer.
        """
        raise NotImplementedError

    @property
    def is_mutable(self) -> bool:
        """Whether a sync may overwrite these bytes in place."""
        return self.lifecycle is Lifecycle.DRAFT

    @property
    def ever_published(self) -> bool:
        """Whether this unit has ever made a promise a URL is holding.

        True forever once set, regardless of whether it is currently served: un-serving
        stops answering for it, it does not un-promise it.
        """
        return self.lifecycle is not Lifecycle.DRAFT

    @property
    def is_served(self) -> bool:
        """Un-served units stay listed but answer 410."""
        return self.served

    @property
    def label(self) -> str:
        """The single word on the page badge and in the catalog's `status`. Display only,
        never a guard.

        Derived rather than stored so that the word on the page cannot disagree with the
        behaviour: the old `status` field was both at once, which is how `beta` came to mean
        a frozen release that an author had every reason to read as a moving one.

        The lifecycle is asked before `maturity`, so a served draft can only ever read
        `draft`. Asking `maturity` first badged `lifecycle: draft` + `maturity: stable` as
        `stable`, and catalogued it so, while the routes were serving those bytes as a draft
        that still follows a branch. Validation refuses that pair as well; the order here is
        what keeps the word honest for a model that did not come through validation.
        """
        if not self.served:
            return "withdrawn"
        if not self.ever_published:
            return "draft"
        return self.maturity or "stable"


@dataclass
class Release(Publication):
    version: str

    @property
    def major(self) -> int:
        return int(self.version.split(".")[0])

    @property
    def slug(self) -> str:
        return f"v{self.version}"

    @property
    def noun(self) -> str:
        return "release"

    @property
    def content_name(self) -> str:
        return f"{self.version}.md"

    @property
    def order_key(self) -> tuple:
        return (0, semver_key(self.version))

    def record_identity(self) -> dict[str, object]:
        return {"version": self.version}


@dataclass
class RuleSet(Publication):
    """One revision of the validation rules for a whole major line.

    It hangs off the major line rather than off a release because that is what the rules
    themselves say: every `.sch` declares the namespace URI, `.../ead/v4`, and not a version.
    Publishing them under `/ead/v4/schematron/<revision>/` therefore matches the file's own
    statement, and an EAD 4.0.1 does not force the same rules to be republished beneath it.

    It is outside `releases:` for a harder reason. A published release may not gain an
    artifact - `compare_to_baseline` refuses it, because what a version publishes is fixed
    once it is published - so rules living inside a release could never be revised without
    minting a new schema version for rules that did not change the schema. Out here, a
    revision is its own write-once unit on its own cadence: EAD 4.0.0 stays frozen, byte for
    byte, while revisions appear and are frozen alongside it.
    """

    revision: str
    applies_to: int
    # The schema version this revision was written and tested against. Only the rules' author
    # knows it, so it is recorded from what they tell us and displayed; nothing is gated on it.
    tested_against: str | None = None
    # The earliest version in the line these rules make sense against, when that is not the
    # whole line. Optional because the usual answer is "the whole line" - rules target the
    # namespace, and the namespace is major-only - but a revision written for behaviour
    # introduced part-way through a line would be wrong applied to the versions before it, and
    # a reader has no way to know that unless we record it.
    minimum_version: str | None = None

    @property
    def slug(self) -> str:
        return f"v{self.applies_to}/{RULES_SEGMENT}/{self.revision}"

    @property
    def noun(self) -> str:
        return "rules revision"

    @property
    def content_name(self) -> str:
        return f"{RULES_SEGMENT}-v{self.applies_to}-{self.revision}.md"

    @property
    def order_key(self) -> tuple:
        return (1, self.applies_to, self.revision)

    def record_identity(self) -> dict[str, object]:
        return {
            "revision": self.revision,
            "applies_to": self.applies_to,
            "tested_against": self.tested_against,
            "minimum_version": self.minimum_version,
        }


@dataclass
class MajorLine:
    major: int
    latest: str
    namespace: str | None = None


@dataclass
class Steward:
    org: str
    homepage: str | None = None
    github: str | None = None
    contacts: list[str] = field(default_factory=list)


@dataclass
class Source:
    type: str
    repo: str
    ref: str | None = None


@dataclass
class Link:
    label: str
    url: str


@dataclass
class Standard:
    id: str
    title: str
    summary: str
    steward: Steward
    source: Source
    major_lines: list[MajorLine]
    releases: list[Release]
    kind: Kind = Kind.SCHEMA
    rules: list[RuleSet] = field(default_factory=list)
    based_on: str | None = None
    links: list[Link] = field(default_factory=list)
    directory: Path | None = None

    # -- lookups ----------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"{BASE_URL}/{self.id}"

    @property
    def content_dir(self) -> Path | None:
        return self.directory / "content" if self.directory else None

    def release(self, version: str) -> Release | None:
        return next((r for r in self.releases if r.version == version), None)

    def major_line(self, major: int) -> MajorLine | None:
        return next((m for m in self.major_lines if m.major == major), None)

    @property
    def has_namespace(self) -> bool:
        return self.kind is Kind.SCHEMA

    def namespace_for(self, major: int) -> str | None:
        """One major line's namespace URI, or None for a standard with no XML vocabulary."""
        if not self.has_namespace:
            return None
        ml = self.major_line(major)
        if ml and ml.namespace:
            return ml.namespace
        return f"{BASE_URL}/{self.id}/v{major}"

    def sorted_releases(self) -> list[Release]:
        """Newest first."""
        return sorted(self.releases, key=lambda r: semver_key(r.version), reverse=True)

    def sorted_major_lines(self) -> list[MajorLine]:
        return sorted(self.major_lines, key=lambda m: m.major, reverse=True)

    def rule_set(self, major: int, revision: str) -> RuleSet | None:
        return next(
            (r for r in self.rules if r.applies_to == major and r.revision == revision), None
        )

    def sorted_rules(self, major: int) -> list[RuleSet]:
        """Every revision for one major line, newest first.

        Sorted as plain strings, which is total and correct because the schema constrains a
        revision to `YYYY-MM` or `YYYY-MM-DD`. That constraint is what earns the `latest`
        pointer below the right to exist: a free-form label would leave "newest" undefined,
        and a moving pointer whose target depends on how someone spelled a revision is worse
        than no pointer at all.
        """
        return sorted(
            (r for r in self.rules if r.applies_to == major), key=lambda r: r.revision, reverse=True
        )

    def latest_rules(self, major: int, available: Callable[[RuleSet], bool] | None = None) -> RuleSet | None:
        """What ``/<id>/v<major>/schematron/latest/`` resolves to, or None if nothing does.

        The newest revision that is both published and served, and deliberately not merely the
        newest served one. A major line's `latest` for releases may point at a draft, but that
        target is written down by a person in `major_lines`; this one is derived by sorting, so
        a draft revision added to track a branch would capture the pointer with nobody
        deciding that it should. The pointer is the URL documentation is told to cite, and what
        it resolves to is served under a dated path with a year-long immutable cache, so aiming
        it at bytes that still follow a branch would have readers cache a moving draft as
        though it were frozen.

        Withdrawn revisions are skipped for the matching reason: their URLs answer 410, so
        pointing the current-rules pointer at one would resolve a live citation into a gone.

        None is a legitimate answer. Until a line has frozen its first revision there are no
        current rules to cite, and the drafts remain reachable at their own dated URLs.

        *available*, when given, also has to accept the revision. The render and the routes pass
        one that asks the document root whether the bytes are there: a newly merged revision
        whose first sync failed is published in the manifest but has nothing on disk, and taking
        the pointer anyway redirected every `latest` citation to a 404 until a sync succeeded.
        """
        return next(
            (
                r for r in self.sorted_rules(major)
                if r.ever_published and r.is_served and (available is None or available(r))
            ),
            None,
        )

    def publications(self) -> list[Publication]:
        """Everything the syncer replicates for this standard, in the order it does it.

        Releases first, because a rules revision's `tested_against` names one and a log read
        top to bottom should meet the version before the rules that cite it.
        """
        return [*self.releases, *self.rules]

    def publication(self, slug: str) -> Publication | None:
        """Look a release or a rules revision up by the path it is served at.

        The slug is the identity the write-once gate compares on, because it is exactly what
        a reader has: `/ead/v4.0.0` and `/ead/v4/schematron/2026-07` cannot collide, both
        halves are already refused a duplicate by validation, and matching on the URL means
        the gate is asking the same question a person would.
        """
        return next((p for p in self.publications() if p.slug == slug), None)


# --------------------------------------------------------------------------- loading


def _validator(root: Path) -> Draft202012Validator:
    """The JSON Schema validator of the workspace at *root*, read from that workspace.

    The schema describes a manifest's shape, for editors and for this first pass. It is not what
    keeps a published URL safe. On a pull request CI runs the base branch's Cairn as well as the
    pull request's, and both read the schema from the checkout under test, which is the pull
    request's own. That is deliberate: one change may add a field and use it, which is how
    `kind` landed, and a schema packaged with the base's Cairn would refuse every such change.

    It is only sound because every rule that decides freezing, routing or safety is enforced
    again in code, which the base branch's copy runs whatever schema the pull request brings:
    see `_semantic_checks`. Before that, a pull request that deleted the if/then requiring a
    published release's `ref` published one without it and passed both write-once steps.
    """
    path = schema_path(root)
    # find_root falls back to whatever it was given when it finds no marker, so a mistyped
    # path arrives here intact and would otherwise surface as a bare FileNotFoundError
    # traceback from read_text, which main() does not catch.
    if not path.is_file():
        raise ManifestError(
            f"{root}: no manifest schema at {path}. Is this a Cairn workspace? "
            f"It needs both standards/ and schemas/standard.schema.json."
        )
    try:
        schema = json.loads(read_text(path))
    except (OSError, DecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{path}: cannot be read as the manifest schema: {exc}") from exc
    # Formats are annotations unless a checker is given, so `released: "not a date"` passed.
    # `uri` needs a third-party parser to be checked; `_link_checks` covers the part that matters.
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def _build(data: dict[str, Any], directory: Path) -> Standard:
    st = data["steward"]
    steward = Steward(
        org=st["org"],
        homepage=st.get("homepage"),
        github=st.get("github"),
        contacts=list(st.get("contacts", [])),
    )
    src = data["source"]
    source = Source(type=src["type"], repo=src["repo"], ref=src.get("ref"))
    major_lines = [
        MajorLine(major=m["major"], latest=m["latest"], namespace=m.get("namespace"))
        for m in data["major_lines"]
    ]
    releases = [
        Release(
            version=r["version"],
            lifecycle=Lifecycle(r["lifecycle"]),
            artifacts=_artifacts(r),
            served=r.get("served", True),
            maturity=r.get("maturity"),
            ref=r.get("ref"),
            released=r.get("released"),
            notes=r.get("notes"),
        )
        for r in data["releases"]
    ]
    rules = [
        RuleSet(
            revision=r["revision"],
            applies_to=r["applies_to"],
            lifecycle=Lifecycle(r["lifecycle"]),
            artifacts=_artifacts(r),
            served=r.get("served", True),
            maturity=r.get("maturity"),
            ref=r.get("ref"),
            released=r.get("released"),
            notes=r.get("notes"),
            tested_against=r.get("tested_against"),
            minimum_version=r.get("minimum_version"),
        )
        for r in data.get("rules", [])
    ]
    return Standard(
        id=data["id"],
        title=data["title"],
        summary=data["summary"],
        steward=steward,
        source=source,
        major_lines=major_lines,
        releases=releases,
        kind=Kind(data.get("kind", Kind.SCHEMA)),
        rules=rules,
        based_on=data.get("based_on"),
        links=[Link(label=l["label"], url=l["url"]) for l in data.get("links", [])],
        directory=directory,
    )


def _artifacts(block: dict[str, Any]) -> list[Artifact]:
    """The artifact list of a release or of a rules revision. One shape, one reader."""
    return [
        Artifact(
            name=a["name"],
            role=a["role"],
            from_=a["from"],
            path=a.get("path"),
            ref=a.get("ref"),
            repo=a.get("repo"),
            asset=a.get("asset"),
            release_tag=a.get("release_tag"),
            url=a.get("url"),
            title=a.get("title"),
        )
        for a in block["artifacts"]
    ]


_LOCATOR_REQUIREMENTS = {
    "repo": ("path",),
    "github-pages": ("path",),
    "release-asset": ("asset",),
    "url": ("url",),
}

# Artifact fields each source type never reads. Refused rather than ignored, because each looks
# as though it means something: `ref` on a release asset reads like it picks the tag, but the
# tag comes from `release_tag`, then the publication's ref, then `source.ref`, so a contributor
# setting it to pin a file pinned nothing.
_LOCATOR_IGNORED = {
    "repo": ("url", "asset", "release_tag"),
    "github-pages": ("ref", "url", "asset", "release_tag"),
    "release-asset": ("ref", "path", "url"),
    "url": ("repo", "ref", "path", "asset", "release_tag"),
}


# Path segments of a GitHub URL Cairn builds: raw.githubusercontent.com/<repo>/<ref>/<path> and
# api.github.com/repos/<repo>/... A `.` or `..` segment, an empty one, or the percent-encoded
# form of either walks out of the repository the manifest names, so the bytes would come from
# somewhere the provenance record does not say. A valid git ref or repository path never has one.
_ENCODED_SEPARATORS = ("%2e", "%2f", "%5c")


def _leaves_its_repository(value: str) -> bool:
    lowered = value.lower()
    if "\\" in value or any(code in lowered for code in _ENCODED_SEPARATORS):
        return True
    return any(segment in ("", ".", "..") for segment in value.split("/"))


# What GitHub allows in an owner and a repository name, in ASCII. A github-pages artifact puts the
# owner into the host name, https://<owner>.github.io, so a `#`, `?`, `@` or `:` there ends the
# host early and the fetch goes wherever the manifest says, while provenance still records
# `from: github-pages`: `evil.example#/x` fetched from evil.example. The schema's pattern only
# asks for one slash and no whitespace, and lets a trailing newline through besides.
_GITHUB_REPO = re.compile(r"\A[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")


def _locator_checks(std: Standard) -> list[str]:
    def check(where: str, field_name: str, value: str | None) -> list[str]:
        if value is None or not _leaves_its_repository(value):
            return []
        return [
            f"{where}: {field_name} {value!r} has an empty, '.' or '..' segment, or an encoded "
            f"separator, so it would fetch from outside the repository it names"
        ]

    def check_repo(where: str, value: str | None) -> list[str]:
        if value is None or _GITHUB_REPO.match(value):
            return []
        return [
            f"{where}: repo {value!r} is not a GitHub owner/name (ASCII letters, digits and '-', "
            f"plus '.' and '_' in the name), so it could send the fetch to another host"
        ]

    errors = check("source", "repo", std.source.repo) + check("source", "ref", std.source.ref)
    errors += check_repo("source", std.source.repo)
    for pub in std.publications():
        errors += check(f"{pub.noun} {pub.slug}", "ref", pub.ref)
        for art in pub.artifacts:
            where = f"{pub.noun} {pub.slug} artifact '{art.name}'"
            for field_name in ("repo", "ref", "path", "release_tag"):
                errors += check(where, field_name, getattr(art, field_name))
            errors += check_repo(where, art.repo)
    return errors


def _pinning_checks(std: Standard) -> list[str]:
    """A published release or rules revision names its own `ref`.

    Without one it inherits `source.ref`, normally a branch: the bytes frozen are whatever the
    branch held on the publishing cycle, every verify pass afterwards reports them changed as
    the branch moves, and a lost directory can only be rebuilt from wherever the branch is now.
    The schema states this as an if/then, but on a pull request the schema in use is the pull
    request's own, so deleting that rule from it published a release with no ref through both
    write-once steps.
    """
    return [
        f"{pub.noun} {pub.slug} is published but has no ref of its own; pin it to the tag or "
        f"commit it is published from"
        for pub in std.publications()
        if pub.ever_published and not pub.ref
    ]


def _major_number_checks(std: Standard) -> list[str]:
    """Every major line number is a whole number of 0 or more, written as one.

    The schema says `integer`, which JSON Schema satisfies with `1.0`: a number with no
    fractional part counts. Python compares 1.0 equal to 1, so every cross-reference agreed, and
    the routes were written for `/<id>/v1.0` while `/<id>/v1`, the namespace URI, went unrouted.
    A bool slips past the same comparisons (`True == 1`) and renders as `vTrue`. Both numbers
    become path segments, of the namespace URL and of every rules revision's directory.
    """
    numbers = [(f"major_lines: major {ml.major!r}", ml.major) for ml in std.major_lines]
    numbers += [
        (f"rules revision {rules.revision}: applies_to {rules.applies_to!r}", rules.applies_to)
        for rules in std.rules
    ]
    return [
        f"{where} is not a whole number of 0 or more (write it without a decimal point)"
        for where, value in numbers
        if type(value) is not int or value < 0
    ]


# The schema's web_url, anchored so that a trailing newline is not let through. Every one of these
# becomes an href on a page or a URL the syncer downloads, and the scheme is the property that
# matters: `javascript:` in a homepage is script running on the standard's page.
_WEB_URL = re.compile(r"\Ahttps?://[^\s]+\Z")


def _link_checks(std: Standard) -> list[str]:
    """Every URL a page links to or the syncer fetches is an absolute http(s) URL.

    The schema says so as well, which is enough for an editor and not for the gate: on a pull
    request the schema in use is the pull request's own.
    """
    urls = [("steward.homepage", std.steward.homepage), ("steward.github", std.steward.github)]
    urls += [(f"links: {link.label!r}", link.url) for link in std.links]
    urls += [
        (f"{pub.noun} {pub.slug} artifact '{art.name}': url", art.url)
        for pub in std.publications()
        for art in pub.artifacts
    ]
    return [
        f"{where} {url!r} is not an absolute http:// or https:// URL"
        for where, url in urls
        if url is not None and not (isinstance(url, str) and _WEB_URL.match(url))
    ]


def _rules_checks(std: Standard) -> list[str]:
    """Consistency the schema cannot express, for the rules line only.

    Every one of these guards a claim shown beside frozen bytes. A revision's label and major
    line are its URL, frozen the moment it is published, so a typo there is permanent. Its
    stated compatibility, `tested_against` and `minimum_version`, is not frozen:
    `compare_to_baseline` allows editing it on a published revision and the sync rewrites the
    provenance record to match, because only the rules' author knows it and a correction is
    worth more than the first answer. So these checks hold on every edit of it, the first one
    included, and keep each version it names one that exists and identifies particular bytes.
    """
    errors: list[str] = []

    seen: set[tuple[int, str]] = set()
    for rules in std.rules:
        # Checked here as well as in the schema, for the same reason as an artifact name: the
        # schema's pattern is ECMA-262, where `$` also matches before a trailing newline, and
        # this label is joined onto the document root and handed to mkdir(). It is also parsed
        # as a date, which no pattern can do: `2026-02-31` has the right shape, is not a day,
        # and sorts above every real revision of that February.
        if not is_dated_revision(rules.revision):
            errors.append(
                f"rules revision {rules.revision!r} is not a calendar date (YYYY-MM or YYYY-MM-DD)"
            )
        key = (rules.applies_to, rules.revision)
        if key in seen:
            errors.append(
                f"duplicate rules revision {rules.revision} for major line v{rules.applies_to}"
            )
        seen.add(key)

        if std.major_line(rules.applies_to) is None:
            errors.append(
                f"rules revision {rules.revision} applies to major line v{rules.applies_to}, "
                f"which has no major_lines entry"
            )

        # Both fields name a version of *this* standard, so both are checkable, and checking
        # them is worth more here than elsewhere: a published release can never be dropped from
        # the manifest, so a reference that resolves today resolves forever. One that does not
        # resolve is a typo, and it would be displayed beside a checksum as though it were a
        # fact somebody had established.
        for field_name, version in (
            ("tested_against", rules.tested_against),
            ("minimum_version", rules.minimum_version),
        ):
            if version is None:
                continue
            target = std.release(version)
            if target is None:
                errors.append(
                    f"rules revision {rules.revision}: {field_name} {version} is not a release "
                    f"of this standard"
                )
                continue
            if target.major != rules.applies_to:
                errors.append(
                    f"rules revision {rules.revision}: {field_name} {version} is in major line "
                    f"v{target.major}, but the revision applies to v{rules.applies_to}"
                )
            # A version number only identifies bytes once that version is frozen. A draft is
            # re-fetched from a branch every cycle, so "tested against 1.1.0" names whatever
            # 1.1.0 happened to be, which is not a statement anyone can act on - and a published
            # revision's page shows it beside frozen checksums as though it were settled. A
            # draft revision may say it, because it is as provisional as the release it names.
            if rules.ever_published and not target.ever_published:
                errors.append(
                    f"rules revision {rules.revision} is published, but its {field_name} names "
                    f"v{version}, which is still a draft. A draft is re-fetched from a branch "
                    f"every cycle, so that version number does not identify any particular "
                    f"bytes; publish v{version} first, or leave this revision as a draft."
                )

        if (
            rules.tested_against
            and rules.minimum_version
            and semver_key(rules.tested_against) < semver_key(rules.minimum_version)
        ):
            errors.append(
                f"rules revision {rules.revision}: tested against {rules.tested_against}, which is "
                f"below its own stated minimum of {rules.minimum_version}"
            )

    return errors


def _version_fields(std: Standard) -> list[tuple[str, str]]:
    fields = [("release version", rel.version) for rel in std.releases]
    fields += [(f"major_line v{ml.major}: latest", ml.latest) for ml in std.major_lines]
    for rules in std.rules:
        for field_name in ("tested_against", "minimum_version"):
            version = getattr(rules, field_name)
            if version is not None:
                fields.append((f"rules revision {rules.revision}: {field_name}", version))
    return fields


def _semantic_checks(std: Standard, manifest_file: Path) -> list[str]:
    """Everything validation refuses beyond the schema's shape. This, not the schema, is the gate.

    Some of these the schema cannot express at all: cross-references, duplicates, real calendar
    dates. The rest restate a schema rule in code, for two reasons. The schema in use on a pull
    request is the pull request's own (see `_validator`). And its patterns are ECMA-262 run
    through Python's `re.search`, where `$` matches before a trailing newline and `\\d` is any
    Unicode digit. Every rule that decides freezing, routing or safety is restated: the id, the
    versions and revision labels, a published unit's own ref, the major line numbers, repo
    names, artifact names, and link schemes. Rules that only describe shape are not, so that a
    pull request may still add a field, a source type or a role and use it in one change.
    """
    errors: list[str] = []
    # Checked here as well as in the schema, like the versions below: the id is written into
    # every nginx location for this standard, and the schema's `$` lets a trailing newline
    # through. Matching the folder name is no defence, because a folder can be named that too.
    if not is_standard_id(std.id):
        errors.append(
            f"id {std.id!r} is not 2 to 40 lowercase ASCII letters, digits and inner hyphens"
        )
    if std.directory and std.id != std.directory.name:
        errors.append(f"id '{std.id}' does not match folder name '{std.directory.name}'")
    if std.id in RESERVED_IDS:
        errors.append(f"id '{std.id}' is reserved: /{std.id} is already part of the site itself")

    for field_name, version in _version_fields(std):
        if not is_semver(version):
            errors.append(f"{field_name} {version!r} is not a version of the form X.Y.Z")

    majors = [ml.major for ml in std.major_lines]
    dupe_majors = sorted({m for m in majors if majors.count(m) > 1})
    if dupe_majors:
        # Each entry emits its own `location = /<id>/vN`, and nginx refuses the duplicate.
        errors.append(f"duplicate major_lines entries: {', '.join(f'v{m}' for m in dupe_majors)}")

    versions = [r.version for r in std.releases]
    dupes = {v for v in versions if versions.count(v) > 1}
    if dupes:
        errors.append(f"duplicate release versions: {', '.join(sorted(dupes))}")

    release_majors = {r.major for r in std.releases}
    for ml in std.major_lines:
        target = std.release(ml.latest)
        if target is None:
            errors.append(f"major_line v{ml.major} latest {ml.latest} has no matching release")
        elif target.major != ml.major:
            errors.append(
                f"major_line v{ml.major} latest {ml.latest} is in major line {target.major}"
            )
        elif not target.is_served:
            errors.append(f"major_line v{ml.major} latest {ml.latest} is withdrawn")

    for major in release_majors:
        if std.major_line(major) is None:
            errors.append(f"release major {major} has no major_lines entry")

    errors.extend(_rules_checks(std))
    errors.extend(_pinning_checks(std))
    errors.extend(_major_number_checks(std))
    errors.extend(_link_checks(std))
    errors.extend(_locator_checks(std))
    errors.extend(_kind_checks(std))

    for rel in std.publications():
        # Refused rather than ignored, like the locator fields: on a draft `maturity` reads as
        # though it describes the bytes, and `maturity: stable` is exactly what badged and
        # catalogued a moving draft as stable. A draft's badge says `draft` whatever is set.
        if rel.maturity and not rel.ever_published:
            errors.append(
                f"{rel.noun} {rel.slug}: maturity '{rel.maturity}' is set on a draft. A draft is "
                f"re-fetched from a branch every cycle, so its badge and catalog status say draft; "
                f"remove maturity and set it in the edit that publishes this {rel.noun}"
            )
        names = [a.name for a in rel.artifacts]
        dupe_names = {n for n in names if names.count(n) > 1}
        if dupe_names:
            errors.append(f"{rel.noun} {rel.slug}: duplicate artifact names: {', '.join(sorted(dupe_names))}")
        for art in rel.artifacts:
            # Checked here as well as in the schema. The schema's pattern has to be ECMA-262 so
            # that editors and other validators agree with us, and there `$` also matches before
            # a trailing newline; this anchor does not. The name is joined onto the unit's
            # directory and handed to atomic_write() and unlink().
            if not is_safe_artifact_name(art.name):
                errors.append(
                    f"{rel.noun} {rel.slug}: artifact name {art.name!r} is not a bare filename"
                )
            # A collision is not merely confusing: the sync writes the artifact and then
            # overwrites that same path with its own metadata, so SHA256SUMS records a checksum
            # for a file holding the provenance document and `sha256sum -c` fails forever. On a
            # published release the restore then leaves non-JSON in provenance.json, which the
            # next cycle refuses as unreadable.
            if art.name in GENERATED_NAMES:
                errors.append(
                    f"{rel.noun} {rel.slug}: artifact name {art.name!r} is a file cairn generates "
                    f"({', '.join(sorted(GENERATED_NAMES))}); it would be overwritten by its own metadata"
                )
            required = _LOCATOR_REQUIREMENTS.get(art.from_, ())
            for field_name in required:
                if not getattr(art, field_name):
                    errors.append(
                        f"{rel.noun} {rel.slug} artifact '{art.name}': from='{art.from_}' requires '{field_name}'"
                    )
            for field_name in _LOCATOR_IGNORED.get(art.from_, ()):
                if getattr(art, field_name):
                    errors.append(
                        f"{rel.noun} {rel.slug} artifact '{art.name}': from='{art.from_}' does not "
                        f"use '{field_name}'; remove it"
                    )
    return errors


def _refuse_symbolic_links(tree: Path) -> None:
    """Refuse *tree* if it, or anything below it, is a symbolic link. Nothing in it is read first.

    Every reader of these files follows links, and git checkouts and Docker's COPY both keep
    them, so a committed link survives into every manifest mode. One named content/overview.md
    and pointing at /proc/self/environ put the syncer's environment, and any GITHUB_TOKEN in it,
    on a public landing page (#51). Nothing here has a reason to be a link, so none may be.

    It runs before standard.yaml is opened because a YAML error quotes the line it failed on,
    which for a link to a secret is the secret.
    """
    links = [tree] if tree.is_symlink() else _links_below(tree) if tree.is_dir() else []
    if links:
        raise ManifestError(
            f"{tree}: symbolic links are refused, and nothing here was read:\n"
            + "".join(f"  - {link}\n" for link in sorted(links))
            + "  cairn would read whatever a link points at and could publish it. Commit the file itself."
        )


def _links_below(directory: Path) -> list[Path]:
    """Every symbolic link under *directory*, found without following any of them."""

    def unlistable(exc: OSError) -> None:
        raise exc

    links: list[Path] = []
    # Raised rather than skipped: a directory this walk cannot see into is one whose links it
    # cannot vouch for, and os.walk's default is to skip it in silence.
    try:
        for parent, dirnames, filenames in os.walk(directory, onerror=unlistable):
            links += [
                Path(parent, name) for name in (*dirnames, *filenames)
                if os.path.islink(os.path.join(parent, name))
            ]
    except OSError as exc:
        raise ManifestError(f"{directory}: cannot be listed to check for symbolic links: {exc}") from exc
    return links


def load_standard(directory: Path, validator: Draft202012Validator | None = None, root: Path | None = None) -> Standard:
    """Load and fully validate a single standard folder."""
    _refuse_symbolic_links(directory)
    manifest_file = directory / "standard.yaml"
    if not manifest_file.is_file():
        raise ManifestError(f"{directory}: missing standard.yaml")
    try:
        data = yaml.safe_load(read_text(manifest_file))
    except (OSError, DecodeError) as exc:
        raise ManifestError(f"{manifest_file}: cannot be read: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ManifestError(f"{manifest_file}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{manifest_file}: top level must be a mapping")

    if validator is None:
        if root is None:
            raise ValueError("load_standard needs a validator or a root")
        validator = _validator(root)

    schema_errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
    if schema_errors:
        lines = [
            f"  - {'/'.join(str(p) for p in e.path) or '<root>'}: {e.message}"
            for e in schema_errors
        ]
        raise ManifestError(f"{manifest_file}: schema validation failed:\n" + "\n".join(lines))

    # _build reads keys the schema has just guaranteed - but the schema it was checked against
    # is the one in *that* workspace, and a baseline worktree carries its own. So a manifest
    # from before a schema change passes its own validator and then meets model code that
    # expects the new shape. A KeyError there is a traceback with no marker and no file name;
    # this says which field and which revision.
    try:
        std = _build(data, directory)
    except (KeyError, TypeError, ValueError) as exc:
        raise ManifestError(
            f"{manifest_file}: valid against the schema beside it, but this build of cairn cannot "
            f"read it ({exc!r}). That normally means the manifest predates a schema change - the "
            f"write-once baseline check compares against another revision, and it cannot span one."
        ) from exc
    sem_errors = _semantic_checks(std, manifest_file)
    if sem_errors:
        raise ManifestError(
            f"{manifest_file}: consistency checks failed:\n" + "\n".join(f"  - {e}" for e in sem_errors)
        )
    return std


def artifact_locator(std: Standard, rel: Publication, art: Artifact) -> dict[str, str | None]:
    """The concrete upstream coordinates an artifact resolves to.

    Precedence is artifact, then release, then standard. It lives here rather than in the
    syncer so the write-once check and the fetch agree by construction. Comparing the literal
    manifest fields instead would miss a `source.ref` move that a frozen release silently
    inherits, which repoints published bytes without touching the release block at all.

    Only the coordinates the artifact's source type actually reads are filled in; the rest are
    None. Including the others made the two disagree: a `from: url` artifact carried the
    inherited repo and ref, so moving `source.repo` was refused as a repoint of bytes it never
    came from; and a release asset carried `artifact.ref`, which the fetch ignores for the
    release tag, so moving the release's ref repointed the download with no change reported.
    """
    repo = art.repo or std.source.repo
    located: dict[str, str | None] = dict.fromkeys(("repo", "ref", "path", "url", "asset"))
    located["from"] = art.from_
    if art.from_ == "url":
        located["url"] = art.url
    elif art.from_ == "github-pages":
        located.update(repo=repo, path=art.path)
    elif art.from_ == "release-asset":
        located.update(repo=repo, ref=art.release_tag or rel.ref or std.source.ref, asset=art.asset)
    else:
        located.update(repo=repo, ref=art.ref or rel.ref or std.source.ref, path=art.path)
    return located


def _kind_checks(std: Standard) -> list[str]:
    """A document standard has no XML vocabulary, so nothing that only means something for one."""
    if std.kind is not Kind.DOCUMENT:
        return []
    errors = [
        f"major_line v{ml.major}: a document standard has no namespace"
        for ml in std.major_lines
        if ml.namespace
    ]
    if std.rules:
        errors.append("rules: a document standard has no schema for validation rules to apply to")
    errors += [
        f"{unit.noun} {unit.slug}: artifact {art.name} has role '{art.role}', which only a "
        f"schema standard can use; use documentation, license or other"
        for unit in std.publications()
        for art in unit.artifacts
        if art.role in SCHEMA_ROLES
    ]
    return errors


def compare_to_baseline(current: list[Standard], baseline: list[Standard]) -> list[str]:
    """Report edits that would break an already-published URL.

    Write-once is a property of a manifest *edit*, so it is checkable the moment the edit is
    proposed, against the manifests as they were before it. Enforcing it only in the syncer
    means the offending change merges green and fails on the deployment instead, where the
    person who can fix it is not looking and the site has already stopped updating.

    A unit is published once its baseline lifecycle is `published`, and stays published for
    every later comparison. Whether it is currently served is deliberately not consulted: an
    earlier version of this function skipped un-served releases entirely, which let a
    published release be un-served in one commit and reverted to `draft` in the next with
    every check below never running.

    Releases and rules revisions go through the identical comparison, because they make the
    identical promise. Writing a second, rules-shaped copy of these checks would leave the
    newer line protected by whichever of them someone remembered to update.
    """
    errors: list[str] = []
    current_by_id = {s.id: s for s in current}

    # Driven from the baseline, because the question is "what was published before, and is it
    # still there?". Iterating the current set instead asks only about standards that still
    # exist, so deleting one outright, or renaming its id (a delete plus an add), was never
    # examined at all and passed the gate clean.
    for was in baseline:
        std = current_by_id.get(was.id)
        if std is None:
            published = [
                p.slug for p in sorted(was.publications(), key=lambda p: p.order_key)
                if p.ever_published
            ]
            if published:
                errors.append(
                    f"{was.id}: the whole standard was removed, but {', '.join(published)} "
                    f"{'is' if len(published) == 1 else 'are'} published. Every URL under "
                    f"/{was.id}/ would stop resolving. If it is being renamed, the old id has to "
                    f"stay published."
                )
            continue
        # /<id>/vN is a namespace document for a schema and a redirect for a document, and
        # every published citation of it was made under the first meaning.
        if std.kind != was.kind and any(p.ever_published for p in was.publications()):
            errors.append(
                f"{std.id}: kind changed from '{was.kind}' to '{std.kind}', but it has published "
                f"releases. That changes what /{std.id}/vN answers for everyone who cited it."
            )
        for old_unit in was.publications():
            if not old_unit.ever_published:
                continue
            errors.extend(_compare_publication(was, old_unit, std))
    return errors


def _compare_publication(was: Standard, old: Publication, std: Standard) -> list[str]:
    """What a manifest edit may not do to one already-published release or rules revision."""
    errors: list[str] = []
    # Matched on the served path, so moving a rules revision to another major line reads as
    # what it is - the old URL is gone - rather than as an edit to the same unit.
    new = std.publication(old.slug)
    if new is None:
        return [
            f"{std.id} {old.slug}: this {old.noun} was published and is now gone. "
            f"Published {old.noun}s must stay in the manifest."
        ]

    # The one forbidden transition. Reverting to draft un-freezes bytes that have already been
    # handed out, which defeats the guarantee just as surely as editing them: the next sync
    # would start overwriting it in place.
    if not new.ever_published:
        errors.append(
            f"{std.id} {old.slug}: lifecycle went from 'published' back to "
            f"'{new.lifecycle}'. That un-freezes a published {old.noun} and lets later "
            f"syncs overwrite it in place. To stop serving it, set served: false instead."
        )

    # Adding to a published unit changes what it publishes, retroactively, exactly as removing
    # does. It also has to be refused because the syncer relies on it: an artifact with no
    # record and no file on a published unit is read as one the volume lost, not one the
    # manifest gained, and without this gate that edit merged green and then failed the
    # standard every cycle with UNVERIFIABLE PUBLISHED FILE, telling the operator to restore a
    # file that had never existed.
    added = sorted({a.name for a in new.artifacts} - {a.name for a in old.artifacts})
    if added:
        errors.append(
            f"{std.id} {old.slug}: artifact(s) added to a published {old.noun}: "
            f"{', '.join(added)}. What a {old.noun} publishes is fixed once it is published; "
            f"publish the addition as a new one."
        )

    lost = sorted({a.name for a in old.artifacts} - {a.name for a in new.artifacts})
    if lost:
        errors.append(
            f"{std.id} {old.slug}: artifact(s) removed from a published {old.noun}: "
            f"{', '.join(lost)}. Those URLs are live; publish the change as a new one."
        )

    # Same URL, different upstream bytes. Compared on the resolved locator rather than the
    # literal fields, so an inherited `source.ref` or unit-level `ref` move is caught even when
    # the artifact block itself is untouched.
    # Grouped by what moved, because one edit to a unit or standard ref repoints every artifact
    # that inherits it, and N copies of the same sentence buries the single change that caused
    # them.
    new_by_name = {a.name: a for a in new.artifacts}
    repoints: dict[str, list[str]] = {}
    for old_art in old.artifacts:
        new_art = new_by_name.get(old_art.name)
        if new_art is None:
            continue
        old_loc = artifact_locator(was, old, old_art)
        new_loc = artifact_locator(std, new, new_art)
        if old_loc == new_loc:
            continue
        detail = "; ".join(
            f"{k}: {old_loc[k]!r} -> {new_loc[k]!r}"
            for k in sorted(old_loc)
            if old_loc[k] != new_loc[k]
        )
        repoints.setdefault(detail, []).append(old_art.name)

    for detail, names in repoints.items():
        errors.append(
            f"{std.id} {old.slug}: source repointed on a published {old.noun} for "
            f"{', '.join(names)} ({detail}). Those URLs are live and their bytes must "
            f"not change; publish the new source as a new one."
        )
    return errors


def load_all(root: Path) -> list[Standard]:
    """Load every standard in the workspace, sorted by id. Raises on the first invalid one."""
    validator = _validator(root)
    base = standards_dir(root)
    if not base.is_dir():
        return []
    # The whole tree, not only the standard folders load_standard walks: a link in a folder
    # with no standard.yaml is skipped below, and refusing it here is what lets validate say
    # there is no link anywhere under standards/.
    _refuse_symbolic_links(base)
    standards: list[Standard] = []
    for directory in sorted(p for p in base.iterdir() if p.is_dir()):
        if not (directory / "standard.yaml").is_file():
            continue
        standards.append(load_standard(directory, validator=validator))
    ids = [s.id for s in standards]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ManifestError(f"duplicate standard ids across manifests: {', '.join(sorted(dupes))}")
    return standards
