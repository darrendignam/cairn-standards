# Manifest reference

Everything Cairn serves is described by one file per standard:

```text
standards/<id>/
├─ standard.yaml         # the manifest
└─ content/
   ├─ overview.md        # landing-page copy
   ├─ <version>.md       # optional notes for one release
   └─ schematron-v<major>-<revision>.md   # optional notes for one rules revision
```

The authoritative field list is the JSON Schema at `schemas/standard.schema.json`, and most
editors will give you completion and inline validation from it. This page explains what the
fields mean and which combinations matter.

---

## Identity

```yaml
id: eaf
title: "Encoded Archival Context - Functions (EAC-F)"
summary: >-
  One or two sentences for the landing page and the catalog.
based_on: "International Standard for Describing Functions (ISDF), 2007"   # optional
```

`id` is the URL segment: `standards.openpreservation.org/<id>`. It must match the folder name,
and it must **not** encode the responsible organisation. Organisations change; the identifier
should not. It is 2 to 40 lowercase ASCII letters, digits and hyphens, with a letter or digit at
each end. `assets` and `healthz` are taken by the site itself and cannot be used.

## Kind

```yaml
kind: document   # optional; the default is schema
```

`schema` (the default) is an XML vocabulary. Its major-line URL `/<id>/vN` is the namespace URI
that instance documents declare, so it answers with a namespace document (RDDL) and negotiates
XML clients to the schema.

`document` is a standard published as files people read: reports, a reference model, a
spreadsheet template. Nothing declares its major-line URL, so `/<id>/vN` redirects to the latest
release of the line and there is no namespace document. A document standard cannot have
`rules`, a major line `namespace`, or an artifact whose role describes part of an XML
vocabulary (`schema`, `relaxng`, `nvdl`, `schematron`, `taglibrary-html`, `taglibrary-pdf`);
its files use `documentation`, `license` or `other`.

Once any release is published, `kind` cannot change: every citation of `/<id>/vN` was made under
one meaning or the other.

## Steward and links

```yaml
steward:
  org: "Technical Subcommittee on Encoded Archival Standards (TS-EAS)"
  homepage: "https://www.loc.gov/ead/"
  github: "https://github.com/SAA-SDT/eas-schemas"
  contacts: ["someone@example.org"]        # optional

links:                                     # optional, shown on the landing page
  - label: "Tag Library (browse online)"
    url: "https://saa-sdt.github.io/EAS-TagLibraries/"
```

The steward is displayed and recorded. It never appears in a URL.

## Where the bytes come from

```yaml
source:
  type: github
  repo: SAA-SDT/eas-schemas
  ref: release_2026_07        # the default git ref
```

Cairn fetches from here. It does not store schema bytes in this repository. `source.ref` is
only a default: a release, a rules revision, or an individual artifact can override it.

## Major lines

```yaml
major_lines:
  - major: 1
    latest: 1.0.0
    namespace: "https://example.org/some/other/uri"   # optional
```

One entry per major version line. `latest` is the concrete release that `/<id>/vN` resolves to,
and it must name a release that exists, is in that major line, and is currently served. It may
name a draft; that is the normal state before a release is published.

`namespace` overrides the declared namespace URI for display and for `catalog.json` only. It
does not move where the document is served. See [The URL contract](url-contract.md).

## Releases

```yaml
releases:
  - version: 1.0.0
    lifecycle: published      # draft | published
    maturity: stable          # optional, published only: alpha | beta | stable | deprecated
    served: true              # optional, default true
    ref: EAS-2026-07          # required once published
    released: "2026-07-31"    # optional, quoted
    notes: "…"                # optional, Markdown
    artifacts:
      - name: eaf.xsd
        role: schema
        from: repo
        path: xml-schemas/eaf/eaf.xsd
        title: "EAC-F 1 W3C XML Schema"
```

Versions are strict three-part semver: `MAJOR.MINOR.PATCH`, all integers written in ASCII
digits. There is no support for pre-release or build suffixes. `1.0.0-rc1` is invalid, and
would also break version sorting, which parses three integers. A version still in preparation
is a `draft`, and its badge says so; to mark a published version as pre-release, use
`maturity: alpha` or `beta`.

`lifecycle`, `served` and `maturity` are three separate fields doing three separate jobs; what
each decides is in [Lifecycle and freezing](lifecycle-and-freezing.md). The short version:
`lifecycle` decides whether the bytes may still change, `served` decides whether the URLs
answer, and `maturity` is a label with no behaviour at all. `maturity` is refused on a draft,
whose badge and catalog `status` always say `draft`.

**Quote the dates.** YAML parses a bare `2026-07-31` as a date object, and the schema requires
a string, so the unquoted form fails validation.

## Rules revisions

Validation rules live beside the releases, not inside them:

```yaml
rules:
  - revision: "2026-07"          # dated label; becomes the URL segment
    applies_to: 1                # the major line
    tested_against: 1.0.0        # optional but wanted; from the rules' author
    minimum_version: 1.0.1       # optional; usually absent
    lifecycle: published
    ref: EAS-Schematron-2026-07
    artifacts:
      - name: eaf.sch
        role: schematron
        from: repo
        repo: SAA-SDT/eas-schematron-validator
        path: schematron/eaf.sch
```

They share every field a release has, and mean the same by them. The whole reasoning, the URL
shapes and the procedure are in
[Publishing a validation-rules revision](publishing-a-rules-revision.md).

## Artifacts

Each artifact is one file to replicate and serve.

```yaml
- name: eaf.xsd            # the filename to serve as, under the version folder
  role: schema             # what it is
  from: repo               # where it comes from
  path: xml-schemas/eaf/eaf.xsd
  title: "EAC-F 1 W3C XML Schema"     # optional, shown on the page
```

The media type comes from the file extension (`.xsd`, `.sch`, `.rng`, `.nvdl` and `.xml` are
`application/xml`; `.pdf`, `.xlsx` and the macro-enabled `.xlsm` have their own registered
types), and it is the same in provenance, the catalog and the HTTP response. There is
no per-artifact override: a new file type is a code change to `util._EXT_MEDIA_TYPES` and
`deploy/mime.types`, which a contract test keeps in agreement.

`role` drives the RDDL nature on the namespace document and the grouping on the landing page.
Valid values: `schema`, `relaxng`, `nvdl`, `schematron`, `taglibrary-html`, `taglibrary-pdf`,
`documentation`, `license`, `other`.

`name` must be a bare filename. It may not begin with a dot, and it may not collide with a file
Cairn generates (`index.html`, `provenance.json`, `SHA256SUMS`) - the sync would write the
artifact and then overwrite it with its own metadata.

### The four source types

| `from` | Also needs | Fetched from |
| --- | --- | --- |
| `repo` | `path`, and a ref from somewhere | `raw.githubusercontent.com/<repo>/<ref>/<path>` |
| `github-pages` | `path` | `https://<owner>.github.io/<name>/<path>`, or `https://<owner>.github.io/<path>` for a `<owner>.github.io` repo |
| `release-asset` | `asset` | a file attached to a GitHub Release |
| `url` | `url` | that absolute URL, verbatim, without credentials |

- `repo` needs a ref from somewhere. If none of `artifact.ref`, the publication's `ref`, or
  `source.ref` is set, the sync fails with a clear error. There is no default-branch
  assumption.
- `release-asset` needs a release tag. It uses `release_tag`, falling back to the publication's
  `ref` or `source.ref`. `asset` is matched against the release's asset names and supports
  globs; matching nothing, or more than one, fails rather than guessing.
- `github-pages` derives the host from the repo, so `repo` must be the Pages repo and `path`
  is the path within the published site. A repo named `<owner>.github.io` is a user or
  organisation site, which GitHub serves from the root of the domain.
- Each type reads only its own fields, and an artifact that sets one its type never reads is
  refused rather than ignored. In particular `ref` on a `release-asset` does not choose the
  tag: use `release_tag`.

| `from` | Reads | Refused on the artifact |
| --- | --- | --- |
| `repo` | `repo`, `ref`, `path` | `url`, `asset`, `release_tag` |
| `github-pages` | `repo`, `path` | `ref`, `url`, `asset`, `release_tag` |
| `release-asset` | `repo`, `release_tag` (as the tag), `asset` | `ref`, `path`, `url` |
| `url` | `url` | `repo`, `ref`, `path`, `asset`, `release_tag` |

Every download, from any source, must finish within 300 seconds and stay under 256 MiB, and
both limits cover the whole download: every redirect it follows and every body read on the
way. It may follow at most 5 redirects, which leaves room beyond the two GitHub itself uses (a
renamed repository, then a release asset's CDN host). A slower, larger or longer-redirecting
download fails that artifact's standard for the cycle rather than holding up the rest of the
registry.

Every download, and every redirect it follows, must also come from a public internet address.
The check is made on the address the connection actually reached, after DNS, so no host can
steer the syncer at loopback, a private or carrier-grade NAT range, a link-local address such
as the 169.254.169.254 cloud metadata endpoint, an IPv6 unique local address, or a multicast,
reserved or unspecified one. A refused address fails the artifact's standard for the cycle and
is not retried.

### DTDs are not supported yet

Cairn serves XSD, RELAX NG, NVDL, Schematron, tag libraries and documentation. It does **not**
yet serve DTDs correctly, which matters because a `DOCTYPE` in an XML header is exactly the
kind of fixed URI this service exists to keep resolving:

```xml
<!DOCTYPE ead SYSTEM "https://standards.openpreservation.org/ead/v2.0.2/ead.dtd">
```

Publish a `.dtd` today and it is served as `application/octet-stream`, because nothing maps the
extension. Some parsers accept that and some refuse it, which is the worst of both.

Four things need changing, and they are small:

1. `util._EXT_MEDIA_TYPES` needs `.dtd`, and almost certainly `.mod` and `.ent` too. A real DTD
   is normally split into modules and entity files that it pulls in by relative reference, so
   serving the DTD without them publishes a document that cannot be resolved. The registered
   media type is `application/xml-dtd` (RFC 3023).
2. `deploy/mime.types` needs the same extensions, or nginx answers with `default_type` while
   provenance records `application/xml-dtd`; the contract test fails until the two agree. Add
   the type to `gzip_types` in `deploy/nginx.conf` as well; DTDs are text and compress well.
3. `schemas/standard.schema.json`'s `role` enum has no `dtd`, so a DTD has to be declared as
   `other` today. That is what drives the RDDL nature and the grouping on the release page.
4. `render.RDDL_NATURE` and `RDDL_PURPOSE` need a `dtd` entry. Without one it falls back to
   `http://rddl.org/natures#resource`, which tells an XML toolchain nothing about what the
   resource is; the nature for a DTD is its media type.

The relative-reference point in (1) is the one to settle before publishing anything: the
modules have to sit beside the DTD under the same version directory and be declared as their
own artifacts, or the DTD resolves at the top and fails one level down. Write-once then applies
to each of those URLs individually.

Nothing here is blocked; it has simply not been needed, because every standard hosted so far is
schema-based.

### Ref and repo precedence

Most specific wins:

```text
artifact.ref  >  the publication's ref  >  source.ref
```

For a `release-asset`, `release_tag` takes the place of `artifact.ref`. The same order applies to
`repo` (artifact, then source), which is how a tag-library PDF is pulled from a different
repository than the schemas. A `url` artifact inherits nothing, so moving `source.repo` or
`source.ref` never counts as repointing it.

This precedence is defined once, in `artifact_locator` (`src/cairn/manifest.py`), and both the
fetch and the write-once check read it from there. That is deliberate: comparing the literal
manifest fields instead would miss a `source.ref` move that a frozen release silently
inherits, which repoints published bytes without the release block changing at all.

**When you pin a release, scan the whole block for the word `ref`** - at `source`, at the
release, and at every artifact - and make sure none of them still names a branch. An artifact
that keeps its own `ref: master` leaves that file floating while everything around it looks
frozen.

## Provenance

For each artifact, Cairn additionally resolves the branch or tag to an exact commit SHA and
records it. That call is best-effort: if GitHub is unreachable or rate-limits it, the sync
still succeeds and records the ref without a commit. Setting a `GITHUB_TOKEN` makes it more
reliable and raises the rate limit, but it is not required.

## What validation checks

`cairn validate` runs the JSON Schema first, then checks of its own. The schema describes the
shape of a manifest, and it is what your editor validates against. The checks in code are the
gate. Every rule that decides what is frozen, how a URL is routed, or what a page links to or
Cairn downloads is enforced in code, even where the schema states it too: on a pull request the
schema in use is the pull request's own, and its patterns let a trailing newline and non-ASCII
digits through. The schema step also enforces formats: `released` must be a calendar date
(`YYYY-MM-DD`). A manifest can be perfectly schema-valid and still fail these:

- nothing under `standards/` is a symbolic link: not `standard.yaml`, not a file in
  `content/`, not a folder. Git keeps a link as a link, and Cairn would read whatever it points
  at and could publish it. This is checked before any manifest is read, and CI asks git the
  same question
- `id` matches the folder name, is not `assets` or `healthz`, and fits the id pattern exactly.
  The schema's pattern lets a trailing newline through, and the id is written into every nginx
  route for the standard
- every version (`version`, `latest`, `tested_against`, `minimum_version`) is exactly `X.Y.Z`
  in ASCII digits. The schema's pattern lets a trailing newline through, which would break the
  generated nginx routes, and Python reads its `\d` as any Unicode digit
- every `major_lines[].major` and every rules revision's `applies_to` is a whole number written
  without a decimal point. JSON Schema counts `1.0` as an integer, and it would be routed as
  `/<id>/v1.0` instead of `/<id>/v1`
- a *published* release or rules revision has a `ref` of its own
- every URL a page links to or Cairn downloads (`links[].url`, `steward.homepage`,
  `steward.github`, an artifact's `url`) is an absolute `http://` or `https://` URL
- no duplicate release versions, and no major line listed twice
- every `major_lines[].latest` names a release that exists, is in that major line, and is served
- every release's major has a `major_lines` entry
- no duplicate artifact names within one release or revision
- each artifact carries the locator field its `from` requires, and none its `from` never reads
- no `repo`, `ref`, `path` or `release_tag` (on the source, a publication or an artifact) has
  an empty, `.` or `..` segment, a backslash, or a percent-encoded separator, any of which
  would fetch from a different repository than the one recorded in provenance
- every `repo` is a GitHub `owner/name` in ASCII letters, digits and hyphens, with `.` and `_`
  also allowed in the name. A `github-pages` artifact puts the owner into the host name, so a
  `#`, `?`, `@` or `:` there would send the fetch to another host. The syncer also refuses a
  Pages URL that does not land on `<owner>.github.io`
- each artifact name is a bare filename and is not one Cairn generates
- a `kind: document` standard has no `rules`, no major line `namespace`, and no XML artifact role
- a rules revision's label is a real calendar date in ASCII digits, and `applies_to` has a
  `major_lines` entry, and no two revisions share a major line and a label
- a revision's `tested_against` and `minimum_version` each name a release of this standard in
  that same major line, and `tested_against` is not below `minimum_version`
- a *published* revision's `tested_against` and `minimum_version` each name a *published*
  release, because a version number only identifies particular bytes once that version is frozen

If `validate` complains about something that looks fine against the schema, it is one of these.

There is a third layer, run on pull requests, that compares your manifests against the branch
you are merging into and refuses edits that would break an already-published URL. It needs a
second checkout, and it is described in [Lifecycle and freezing](lifecycle-and-freezing.md).

## Prose beside the manifest

`content/overview.md` is rendered into the standard's landing page. `content/<version>.md` and
`content/schematron-v<major>-<revision>.md` are optional notes for one publication; the `notes:`
field in the manifest does the same job for shorter text.

It is Markdown with the `extra` extensions (tables, footnotes, definition lists, fenced code,
abbreviations, `{: }` attributes), and the overview also gets `[TOC]` and heading ids. What it
renders to is rebuilt from an allowlist before it reaches a page, so prose can format and link
but never run anything:

- Raw HTML for anything Markdown would not produce itself (`<script>`, `<iframe>`, `<style>`,
  `<form>`, and so on) is shown on the page as text. HTML comments are dropped, so notes to the
  next editor stay out of the page.
- `{: }` attributes may set `id`, `class` and `title`, besides the ones Markdown itself writes
  (a link's URL, an image's `alt`). `style` and event handlers such as `onclick` are removed.
- A link or image URL must be `http:`, `https:`, `mailto:`, or relative (`/ead`, `../eac`,
  `#section`). Any other scheme, `javascript:` and `data:` included, is removed, and the text
  stays on the page unlinked.
- Images load only from this site: the Content-Security-Policy refuses any other host.
- Table column alignment works as usual.

Anything removed or shown as text is logged by the build as `unsafe markup neutralised`, naming
the page it was on.

All of it is optional. A file that cannot be read does not fail the build: the page falls back
to the one-line summary, and the run reports `CONTENT UNREADABLE` so the omission is not silent.
A file that is a symbolic link, or resolves outside the standard's folder, is refused the same
way rather than read; `cairn validate` refuses it before the build gets that far.
