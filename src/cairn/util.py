"""Small shared helpers: HTTP client, hashing, MIME inference, semver, durable writes."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path

import httpx

from . import __version__

# Everything written into the document root is read by nginx running as an unprivileged
# user, and nginx answers 403 for a file it cannot open. `tempfile.mkstemp` creates 0600
# and `os.replace` carries that mode onto the destination, so the mode is set explicitly
# rather than inherited from the temp file's default.
PUBLISHED_MODE = 0o644

# Files only. Directories are left to `umask 022`, set by the syncer before it runs (see
# deploy/sync-loop.sh), so every directory this service creates is 0755 by construction.
# Setting them explicitly here instead means walking a path and widening what it finds, and
# `path.parents` does not stop at anything in particular.

USER_AGENT = f"cairn/{__version__} (+https://standards.openpreservation.org)"

# What Cairn records as each file's media type, in provenance, the catalog and on pages.
# nginx serves by extension from deploy/mime.types, and tests/test_nginx_contract.py
# checks every entry here against the real nginx, so recorded and served cannot differ.
_EXT_MEDIA_TYPES = {
    ".xsd": "application/xml",
    ".rng": "application/xml",
    ".nvdl": "application/xml",
    ".sch": "application/xml",
    ".xml": "application/xml",
    ".xhtml": "application/xhtml+xml",
    ".html": "text/html",
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".json": "application/json",
    ".txt": "text/plain",
    ".css": "text/css",
}


RAW_BASE = "https://raw.githubusercontent.com"
API_BASE = "https://api.github.com"

# The token raises GitHub's rate limits on the two hosts Cairn fetches from, and is a credential
# everywhere else. Exact host, https and the default port only: a suffix match would hand it
# to api.github.com.attacker.example, and a manifest names its `from: url` hosts freely.
_GITHUB_TOKEN_HOSTS = frozenset(httpx.URL(base).host for base in (RAW_BASE, API_BASE))


def _token_allowed(url: httpx.URL) -> bool:
    return url.scheme == "https" and url.host in _GITHUB_TOKEN_HOSTS and url.port is None


class _GitHubToken(httpx.Auth):
    """Bearer token on a request that starts at a GitHub host Cairn fetches from.

    httpx runs an auth flow once per request, before following redirects, so a chain that
    starts anywhere else never gains the token - not even when it is redirected onto GitHub,
    where the token could read a private repository on behalf of a manifest's third-party URL.
    """

    def __init__(self, token: str) -> None:
        self._header = f"Bearer {token}"

    def auth_flow(self, request: httpx.Request):
        if _token_allowed(request.url):
            request.headers["Authorization"] = self._header
        yield request


def _drop_foreign_authorization(request: httpx.Request) -> None:
    """Request hook, run on every redirect hop: no Authorization header leaves for another host.

    httpx already strips it on a cross-origin redirect. This states the rule here instead of
    relying on that one, including for the same-origin cases httpx lets through.
    """
    if not _token_allowed(request.url):
        request.headers.pop("Authorization", None)


# Bounds on one fetch: a request, every redirect it follows, and every body read on the way.
# httpx's timeout applies to each read, so an upstream that sends a byte every 29 seconds never
# trips it, and the whole body is held in memory: either way one hostile or broken `from: url`
# host could stall the single-threaded sync loop indefinitely.
MAX_RESPONSE_BYTES = 256 * 1024 * 1024
RESPONSE_DEADLINE_SECONDS = 300.0

# GitHub's own redirects take at most two: a renamed repository's 301, then a release asset's
# 302 to its CDN host. Five leaves room for an http-to-https upgrade and a canonical host on a
# `from: url` source. httpx's default of twenty is a browser's allowance, and a chain that long
# is a loop or a host spending the fetch's budget on purpose.
MAX_REDIRECTS = 5


class ResponseTooLarge(httpx.TransportError):
    """A response declared, or delivered, more bytes than any artifact Cairn serves should have."""


class NonPublicAddress(httpx.TransportError):
    """A response came from an address off the public internet, or one the transport did not report.

    A manifest names its `from: url` hosts freely and any upstream can redirect, so without this
    a host could point the syncer at loopback, the private network around it or a cloud metadata
    endpoint, and Cairn would publish whatever answered at a public URL on every cycle.
    """


# IPv6 spellings of an IPv4 address, judged as the address they reach. A dual-stack socket
# connects to an IPv4-mapped address over IPv4, so `::ffff:127.0.0.1` is loopback, and a NAT64
# gateway translates its well-known prefix to the IPv4 address in the last 32 bits.
_IPV4_CARRYING_NETWORKS = (
    ipaddress.IPv6Network("::ffff:0:0/96"),
    ipaddress.IPv6Network("64:ff9b::/96"),
)


def is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether *address* is on the public internet rather than anywhere near the syncer.

    `is_global` alone is not the test. Python counts multicast and IPv6 site-local addresses as
    global, and both IPv6 forms above fall inside the reserved `::/8`, which would refuse every
    public address reached through them.
    """
    if isinstance(address, ipaddress.IPv6Address):
        if any(address in network for network in _IPV4_CARRYING_NETWORKS):
            return is_public_address(ipaddress.IPv4Address(int(address) & 0xFFFF_FFFF))
        if address.is_site_local:
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved)


def _peer_address(response: httpx.Response) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address the socket behind *response* is connected to, or None if it cannot be told.

    Taken from the connection rather than from a lookup of the URL's host, because a lookup made
    to check the name is not the one made to connect: a hostile DNS server answers the first
    with a public address and the second with 127.0.0.1.
    """
    stream = response.extensions.get("network_stream")
    try:
        peer = stream.get_extra_info("server_addr") if stream is not None else None
        return ipaddress.ip_address(peer[0]) if peer else None
    except (OSError, ValueError):
        return None


_BUDGET_EXTENSION = "cairn.fetch_budget"


class _FetchBudget:
    """The time and bytes left to one fetch, shared by every hop of its redirect chain.

    One per request, not per hop. httpx calls the transport once per hop, and bounds set there
    restarted with every redirect: a chain of twenty slow hops held the loop for over an hour
    against a documented five minutes, each hop free to add MAX_RESPONSE_BYTES to the response
    history held in memory. The transport stores the budget in the request's extensions, which
    httpx copies onto the request it builds for each redirect, so every hop draws on the same one.

    A retry is a new request with a budget of its own. Only an attempt that failed fast is
    retried, so retrying adds seconds to a fetch, not another five minutes.

    It is checked as body bytes arrive and as each body ends. A hop's response headers are not
    seen arriving, so they are bounded only by httpx's per-read timeout: a host dripping header
    bytes is stopped at the first check after the headers complete, not at the deadline.
    """

    def __init__(self, deadline: float, clock) -> None:
        self._deadline = deadline
        self._clock = clock
        self._received = 0

    def admit(self, declared: str, request: httpx.Request) -> None:
        remaining = MAX_RESPONSE_BYTES - self._received
        if declared.isdigit() and int(declared) > remaining:
            raise ResponseTooLarge(
                f"response declares {declared} bytes, more than the {remaining} left to this download",
                request=request,
            )

    def spend(self, size: int, request: httpx.Request) -> None:
        self._received += size
        if self._received > MAX_RESPONSE_BYTES:
            raise ResponseTooLarge(f"download passed {MAX_RESPONSE_BYTES} bytes", request=request)
        self.check_deadline(request)

    def check_deadline(self, request: httpx.Request) -> None:
        if self._clock() > self._deadline:
            raise httpx.ReadTimeout(
                f"download took longer than {RESPONSE_DEADLINE_SECONDS:.0f}s", request=request
            )


class _BoundedStream(httpx.SyncByteStream):
    def __init__(self, inner: httpx.SyncByteStream, request: httpx.Request, budget: _FetchBudget) -> None:
        self._inner = inner
        self._request = request
        self._budget = budget

    def __iter__(self):
        for chunk in self._inner:
            self._budget.spend(len(chunk), self._request)
            yield chunk
        # A redirect often has no body at all, so without this a hop whose headers arrived after
        # the deadline would still be followed. httpx reads each redirect's body before following
        # it, which makes this the check that stops a new hop starting once time is up.
        self._budget.check_deadline(self._request)

    def close(self) -> None:
        self._inner.close()


class _BoundedTransport(httpx.BaseTransport):
    """Applies the address policy to every hop, and one _FetchBudget to the fetch as a whole.

    httpx calls a transport once per redirect hop, so every hop's address is checked, after the
    response headers arrive and before its body is read or its redirect followed.
    """

    def __init__(
        self, inner: httpx.BaseTransport, clock=time.monotonic, address_allowed=is_public_address
    ) -> None:
        self._inner = inner
        self._clock = clock
        self._address_allowed = address_allowed

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        budget = request.extensions.get(_BUDGET_EXTENSION)
        if budget is None:
            budget = _FetchBudget(self._clock() + RESPONSE_DEADLINE_SECONDS, self._clock)
            request.extensions[_BUDGET_EXTENSION] = budget
        response = self._inner.handle_request(request)
        try:
            self._admit(request, response, budget)
        except httpx.TransportError:
            response.close()
            raise
        response.stream = _BoundedStream(response.stream, request, budget)
        return response

    def _admit(self, request: httpx.Request, response: httpx.Response, budget: _FetchBudget) -> None:
        address = _peer_address(response)
        if address is None:
            # Refused rather than waved through: a dependency upgrade that stopped reporting the
            # peer would otherwise switch this check off without a single failing fetch.
            raise NonPublicAddress(
                f"{request.url.host} answered from an address the transport did not report",
                request=request,
            )
        if not self._address_allowed(address):
            raise NonPublicAddress(
                f"{request.url.host} answered from {address}, which is not a public address",
                request=request,
            )
        budget.admit(response.headers.get("Content-Length", ""), request)

    def close(self) -> None:
        self._inner.close()


def http_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """An HTTP client with our UA, sending GITHUB_TOKEN (or GH_TOKEN) to GitHub hosts only.

    Fetches only from public addresses, on every hop. Passing a *transport* replaces the network
    but not that check, so a test transport has to say which address answered.
    """
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    return httpx.Client(
        headers={"User-Agent": USER_AGENT},
        auth=_GitHubToken(token) if token else None,
        event_hooks={"request": [_drop_foreign_authorization]},
        timeout=30.0,
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        transport=_BoundedTransport(transport or httpx.HTTPTransport()),
    )


class DecodeError(ValueError):
    """A file's bytes are not valid UTF-8.

    Separate from being unable to read the file at all, because the two mean different things
    about the volume and want different responses. Named rather than left as UnicodeDecodeError
    because that is a ValueError, so it slips past every `except OSError` in the codebase and
    arrives at the top level as a traceback - which took the whole registry down when it
    happened during a render.
    """


def read_text(path: Path) -> str:
    """Read *path* as UTF-8, raising DecodeError instead of UnicodeDecodeError.

    Every caller has to handle both "cannot read it" and "read it, and it is not text". Only
    the first was ever caught, in five separate places.
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        # No path in the message. Every caller has one and adds it; including it here put it
        # in the operator-facing text twice, and the class name made three.
        raise DecodeError(f"not valid UTF-8 (byte {exc.start}: {exc.reason})") from exc


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# The manifest schema constrains artifact names to this, but provenance.json is written by
# cairn and read back without a schema, so nothing checked it on the way in. Every name in it
# is resolved against a release directory, and one of them is passed to unlink() by the orphan
# reaper: a record holding "../../../something" deleted a file outside the document root and
# the run reported success.
# The negative lookahead is the whole point: "." and ".." match the character class, so without
# it a record naming ".." was accepted, listed as an orphan, and reached (vdir / "..").unlink()
# - which raises EISDIR, failing that release on every cycle with an OSError carrying no marker.
# `\Z`, not `$`: `$` also matches before a trailing newline, so "demo.xsd\n" passed a check
# whose whole job is to insist on a bare filename - and that name is joined onto the release
# directory and handed to unlink() and atomic_write().
#
# No leading dot, which rules out more than `.` and `..`. `.cairn-tmp-*` is what the stranded
# temp-file reaper globs for, so an artifact named that way was published, recorded, and then
# deleted by the tidy step with nothing to rewrite it. And deploy/nginx.conf answers 404 for
# any path segment starting with a dot, so every such artifact would be recorded as published
# under a URL that can never resolve.
_SAFE_ARTIFACT_NAME = re.compile(r"\A[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def is_safe_artifact_name(name: str) -> bool:
    """Whether *name* is a bare filename an artifact may be published under."""
    return _SAFE_ARTIFACT_NAME.match(name) is not None


# A standard's id is the top-level URL segment: it is written into every nginx location block for
# that standard and joined onto the document root. The manifest gate and the document-root scan
# share this predicate so they cannot disagree about what a standard's folder may be called.
# `\Z`, not `$`, for the reason the artifact name above spells out: `id: "ab\n"` in a folder of
# that name validated, split the generated routes across two lines, and `nginx -t` refused the
# whole file, freezing routing for every standard in the registry.
_STANDARD_ID = re.compile(r"\A[a-z0-9]([a-z0-9-]*[a-z0-9])?\Z")
_STANDARD_ID_LENGTH = range(2, 41)


def is_standard_id(value: str) -> bool:
    """Whether *value* may name a standard: 2 to 40 lowercase ASCII letters, digits and hyphens,
    with a letter or digit at each end."""
    return len(value) in _STANDARD_ID_LENGTH and _STANDARD_ID.match(value) is not None


# A rules revision label is a dated `YYYY-MM` or `YYYY-MM-DD`, and it is checked here for the
# same two reasons the artifact name above is. It becomes a path segment that is joined onto
# the document root and handed to mkdir(), so `..` in it escapes the tree; and the schema's
# copy of this pattern has to be ECMA-262, where `$` also matches before a trailing newline.
#
# Dated rather than free-form so that "newest" is decidable by sorting the labels. The moving
# `latest` pointer resolves by that order, and a label nobody can order leaves the pointer's
# target depending on manifest sequence. It also keeps the word `latest` out of the revision
# space, so a revision can never shadow the pointer that resolves to it.
#
# `[0-9]`, not `\d`: in a Python pattern `\d` is any Unicode decimal digit, and strptime reads
# them too. A revision written in fullwidth digits looks like `2026-07`, one in Arabic-Indic
# digits does not, and both validated as real dates and sorted above every ASCII revision, so
# either took `latest` for good - a published revision can never leave the manifest.
_SAFE_REVISION = re.compile(r"\A[0-9]{4}-(0[1-9]|1[0-2])(-(0[1-9]|[12][0-9]|3[01]))?\Z")


def is_dated_revision(label: str) -> bool:
    """Whether *label* is a real calendar date, `YYYY-MM` or `YYYY-MM-DD`.

    The shape is not enough, because sorting is what the moving `latest` pointer resolves by
    and a label that sorts high wins it. `2026-13` is not a month, but it sorts above every
    real revision of 2026 and would take the pointer from them; so would `2026-99`. A published
    revision can never be removed from the manifest either, so the typo and the URL it reserves
    are permanent - `served: false` hides it and hands the pointer back, but the segment stays
    spent.

    The regex rules out the months and the day numbers that can never exist; the parse rules out
    the ones that exist only in some months, which no pattern can express.
    """
    if not _SAFE_REVISION.match(label):
        return False
    try:
        datetime.strptime(label, "%Y-%m-%d" if len(label) == 10 else "%Y-%m")
    except ValueError:
        return False
    return True


def is_provenance_record_set(data: object) -> bool:
    """Whether *data* is a provenance document the rest of this codebase can index into.

    Both readers key every record by name, so a structurally malformed document surfaces as a
    TypeError or KeyError from deep inside a loop: the sync's plan phase, the render's page
    loop. Two copies of this check drifted apart once already - render learned to reject valid
    JSON of the wrong shape a release after the sync did.

    The name is checked, not merely its type. Callers join it onto a release directory and one
    of them unlinks the result, so a record is only usable if every name in it is a bare
    filename. Rejecting it here makes a record holding a traversal name damage, which is what
    it is, rather than an instruction.

    It lives here rather than in sync because it is a pure predicate over a parsed document,
    and importing it from sync gave the renderer a dependency on the one module in the package
    that does network I/O, pointing the arrow from render to sync for four lines of structure.
    """
    return (
        isinstance(data, dict)
        and isinstance(data.get("artifacts"), list)
        and all(
            isinstance(a, dict)
            and isinstance(a.get("name"), str)
            and is_safe_artifact_name(a["name"])
            for a in data["artifacts"]
        )
    )


# Temp files are created in the destination directory, which for most callers is inside the
# public document root, so they need a name that is both recognisable for cleanup and not
# served. nginx denies dotfiles (deploy/nginx.conf); a random mkstemp name was neither.
TEMP_PREFIX = ".cairn-tmp-"


def _fsync_dir(directory: Path) -> None:
    """Persist a rename itself, not just the bytes it points at.

    Best-effort: some filesystems refuse to fsync a directory, and failing to harden a
    rename is not a reason to fail a write that has already succeeded.
    """
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    """Write bytes via a temp file in the same directory, then rename over the target.

    Every write into the document root goes through here, so a reader never observes a
    partial file: the syncer can be killed mid-cycle and the render step rewrites pages in
    place while nginx is serving them.

    `os.fdopen` takes ownership of the descriptor so it is closed exactly once, including
    when the write itself fails. Closing it twice by hand would raise EBADF from the second
    attempt, masking the real error and skipping the temp-file cleanup.

    The data is fsynced before the rename and the directory after it. Without that, rename is
    atomic against other readers but not against power loss: on a crash the metadata can land
    while the blocks behind it do not, leaving a published artifact that is zero-length or
    partly zeroed while its name and its recorded checksum both insist it is intact. That is
    the one failure this service is least able to detect after the fact.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=TEMP_PREFIX)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, PUBLISHED_MODE)
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except Exception:
        Path(tmp).unlink(missing_ok=True)
        raise


def _reap(paths) -> int:
    """Delete each path, counting successes. Best-effort, and never raises."""
    removed = 0
    try:
        candidates = list(paths)
    except OSError:
        return 0
    for stray in candidates:
        try:
            stray.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def reap_temp_files(directory: Path) -> int:
    """Delete leftover temp files in *directory*, returning how many were removed.

    A process killed between creating a temp file and renaming it leaves the file behind.
    Nothing else would ever remove it: the orphan reaper only considers names recorded in
    provenance, so a stray would accumulate permanently in a directory documented as
    write-once. Best-effort, and never a reason to fail a sync.
    """
    return _reap(directory.glob(f"{TEMP_PREFIX}*"))


# A dotfile, so nginx refuses to serve it, and not `.cairn-tmp-*`, so nothing reaps it.
SITE_LOCK_NAME = ".cairn-lock"


@contextmanager
def exclusive_site_lock(site: Path, log=print):
    """Hold the document root for one `cairn sync` or `cairn build` at a time.

    The render reaps every `.cairn-tmp-*` under the root, and the sync writes through exactly
    such files. A manual `cairn sync --standard` on the deployment's volume - which the
    publishing runbook asks for - running while the loop rendered could lose its in-flight
    temp file and fail mid-publication. A second run waits rather than failing, because the
    loop's steps are short and the manual run is usually the one a person is watching.
    """
    site.mkdir(parents=True, exist_ok=True)
    with open(site / SITE_LOCK_NAME, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"Waiting for another cairn run to finish with {site} ...")
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def reap_temp_tree(directory: Path) -> int:
    """Same, for every directory under *directory*.

    The sync only reaps release directories belonging to a plan it finished, which leaves out
    everything the render writes (the registry index, the per-standard pages, the namespace
    documents, the assets) and the release directories of any standard whose plan raised.
    """
    return _reap(directory.rglob(f"{TEMP_PREFIX}*"))


class ModeRepair(StrEnum):
    """Outcome of a permission repair. FAILED and UNCHANGED must not look alike."""

    UNCHANGED = "unchanged"  # already readable, or not there to repair
    REPAIRED = "repaired"    # widened to PUBLISHED_MODE
    FAILED = "failed"        # still unreadable, and we cannot fix it


def ensure_published_mode(path: Path) -> ModeRepair:
    """Widen *path* to PUBLISHED_MODE if it is not already readable by the web server.

    Frozen artifacts are never rewritten, so a file left unreadable by an earlier bug would
    stay a 403 forever. Repairing it here costs one stat per sync and needs no re-fetch.

    Failing is not a reason to fail the sync - a read-only mount or a file owned by another
    user is out of our hands - but it must be distinguishable from success. Returning a bare
    False for both meant a permanent 403 was reported identically to "nothing to do", so
    nothing counted it and nothing logged it.
    """
    try:
        current = path.stat().st_mode & 0o777
    except FileNotFoundError:
        return ModeRepair.UNCHANGED
    except OSError:
        return ModeRepair.FAILED
    if current == PUBLISHED_MODE:
        return ModeRepair.UNCHANGED
    try:
        path.chmod(PUBLISHED_MODE)
    except OSError:
        return ModeRepair.FAILED
    return ModeRepair.REPAIRED


def media_type_for(name: str) -> str:
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot != -1 else ""
    return _EXT_MEDIA_TYPES.get(ext, "application/octet-stream")


# Re-checked with a strict anchor for the same reason as an artifact name: the schema's pattern
# is ECMA-262, where `$` also matches before a trailing newline. A version is written into
# comments and paths in the generated routes file, so `1.0.0\n` validated, split a comment,
# and left a bare line that nginx refused.
#
# `[0-9]` rather than `\d`, which in a Python pattern matches any Unicode digit: `int()` parses
# those as well, so `١.٠.٠` passed, sorted as 1.0.0, and was written into the routes and the
# document root as a URL segment nobody could type.
_SEMVER = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+\Z")


def is_semver(value: str) -> bool:
    return _SEMVER.match(value) is not None


def semver_key(version: str) -> tuple[int, int, int]:
    parts = version.split(".")
    if len(parts) != 3:
        raise ValueError(f"expected X.Y.Z version, got {version!r}")
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        raise ValueError(f"expected X.Y.Z version, got {version!r}")
