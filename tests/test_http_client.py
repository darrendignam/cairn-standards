"""What the shared HTTP client sends and what it will accept back.

Which requests carry the GitHub token, on every hop of every redirect chain; which addresses a
response may come from, so no upstream can turn the syncer on its own network; and the bounds
on one fetch, redirects included, so no upstream can hold the single-threaded sync loop.

The token only raises GitHub's rate limits, but it is a credential, and a manifest names its
`from: url` hosts freely. So the rule is checked from the wire's point of view, through a transport that
records each hop's headers, rather than by inspecting the client's configuration.
"""

from __future__ import annotations

import http.server
import ipaddress
import socket
import threading

import httpx
import pytest

import cairn.util as util_module
from cairn.util import (
    API_BASE,
    RAW_BASE,
    USER_AGENT,
    NonPublicAddress,
    ResponseTooLarge,
    _BoundedTransport,
    http_client,
    is_public_address,
)

TOKEN = "test-token-value"
BEARER = f"Bearer {TOKEN}"

# raw.githubusercontent.com answers from this. Any public address would satisfy the policy; a
# real one keeps the side of it that production depends on under test.
PUBLIC_ADDRESS = "185.199.108.133"


class Peer:
    """httpcore's network stream, reduced to the one question the transport asks of it."""

    def __init__(self, address: str):
        self.address = address

    def get_extra_info(self, info: str):
        return (self.address, 443) if info == "server_addr" else None


def answered_from(address: str = PUBLIC_ADDRESS) -> dict:
    """Response extensions saying which address answered, as the real transport's do."""
    return {"network_stream": Peer(address)}


class Recorder:
    """A transport that records (url, Authorization) per hop and follows a redirect table."""

    def __init__(self, redirects: dict[str, str] | None = None):
        self.redirects = redirects or {}
        self.hops: list[tuple[str, str | None]] = []
        self.user_agents: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.hops.append((url, request.headers.get("Authorization")))
        self.user_agents.append(request.headers.get("User-Agent"))
        if url in self.redirects:
            location = {"Location": self.redirects[url]}
            return httpx.Response(302, headers=location, extensions=answered_from())
        return httpx.Response(200, content=b"ok", extensions=answered_from())

    def fetch(self, url: str, method: str = "GET") -> list[tuple[str, str | None]]:
        with http_client(transport=httpx.MockTransport(self)) as client:
            response = client.request(method, url)
        assert response.status_code == 200, f"{url}: {response.status_code}, hops {self.hops}"
        return self.hops


@pytest.fixture
def token(monkeypatch):
    # Developers using `gh` often have GH_TOKEN set as well, and conftest does not scrub it.
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.delenv("GH_TOKEN", raising=False)


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def test_without_a_token_nothing_is_attached(no_token):
    hops = Recorder().fetch(f"{API_BASE}/repos/o/r/commits/main")
    assert hops == [(f"{API_BASE}/repos/o/r/commits/main", None)], hops


@pytest.mark.parametrize("url", [f"{API_BASE}/repos/o/r/commits/main", f"{RAW_BASE}/o/r/v1/a.xsd"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_the_token_reaches_the_github_hosts_cairn_fetches_from(token, url, method):
    hops = Recorder().fetch(url, method)
    assert hops == [(url, BEARER)], hops


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/x.pdf",
        "https://github.com/o/r/releases/download/v1/a.pdf",
        "https://o.github.io/r/a.pdf",
        "https://objects.githubusercontent.com/x",
        "https://release-assets.githubusercontent.com/x",
        "https://api.github.com.example.org/x",
        "https://evil-raw.githubusercontent.com.example/x",
        "http://api.github.com/x",
        "http://raw.githubusercontent.com/o/r/v1/a.xsd",
        "https://api.github.com:8443/x",
    ],
)
def test_the_token_never_reaches_another_host(token, url):
    hops = Recorder().fetch(url)
    assert hops == [(url, None)], hops


def test_a_redirect_off_github_does_not_carry_the_token(token):
    start = f"{API_BASE}/repos/o/r/releases/assets/1"
    away = "https://example.org/landing.pdf"
    hops = Recorder({start: away}).fetch(start)
    assert hops == [(start, BEARER), (away, None)], hops


def test_a_redirect_onto_github_does_not_gain_the_token(token):
    start = "https://example.org/moved.xsd"
    onto = f"{RAW_BASE}/private-owner/private-repo/main/secret.xsd"
    hops = Recorder({start: onto}).fetch(start)
    assert hops == [(start, None), (onto, None)], hops


def test_a_redirect_between_the_github_hosts_does_not_carry_the_token(token):
    start = f"{API_BASE}/repos/o/r/contents/a.xsd"
    raw = f"{RAW_BASE}/o/r/main/a.xsd"
    hops = Recorder({start: raw}).fetch(start)
    assert hops == [(start, BEARER), (raw, None)], hops


def test_a_same_host_redirect_keeps_the_token(token):
    # The API answers 301 for a renamed repository, to a stable id-based URL on the same host.
    start = f"{API_BASE}/repos/old-name/r/commits/main"
    renamed = f"{API_BASE}/repositories/1/commits/main"
    hops = Recorder({start: renamed}).fetch(start)
    assert hops == [(start, BEARER), (renamed, BEARER)], hops


def test_gh_token_is_used_when_github_token_is_unset(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "gh-cli-token")
    hops = Recorder().fetch(f"{RAW_BASE}/o/r/v1/a.xsd")
    assert hops == [(f"{RAW_BASE}/o/r/v1/a.xsd", "Bearer gh-cli-token")], hops


def test_the_user_agent_is_still_sent_on_every_hop(token):
    start = "https://example.org/a"
    recorder = Recorder({start: "https://example.org/b"})
    recorder.fetch(start)
    assert recorder.user_agents == [USER_AGENT, USER_AGENT], recorder.user_agents


# --- bounds on a single response ---------------------------------------------------------

class SteppingClock:
    """Advances by *step* seconds each time it is read, so a drip can be simulated instantly."""

    def __init__(self, step: float):
        self.now = 0.0
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def _dripping(chunks: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=(b"x" for _ in range(chunks)), extensions=answered_from())
    return handler


def test_a_dripping_response_is_cut_off_at_the_deadline():
    # 29s per chunk never trips httpx's per-read timeout; ten of them pass the 300s deadline.
    transport = _BoundedTransport(httpx.MockTransport(_dripping(100)), clock=SteppingClock(29.0))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(httpx.ReadTimeout, match="longer than 300s") as caught:
            client.get("https://example.org/slow.pdf")
    print(caught.value)


def test_a_prompt_response_is_untouched():
    transport = _BoundedTransport(httpx.MockTransport(_dripping(5)), clock=SteppingClock(1.0))
    with httpx.Client(transport=transport) as client:
        assert client.get("https://example.org/a.pdf").content == b"xxxxx"


def test_a_declared_oversize_response_is_refused_before_its_body(no_token):
    def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Length": str(util_module.MAX_RESPONSE_BYTES + 1)},
            content=b"",
            extensions=answered_from(),
        )

    with http_client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ResponseTooLarge, match="declares") as caught:
            client.get("https://example.org/huge.pdf")
    print(caught.value)


def test_an_undeclared_oversize_response_is_cut_off_while_streaming(no_token, monkeypatch):
    monkeypatch.setattr(util_module, "MAX_RESPONSE_BYTES", 3)
    with http_client(transport=httpx.MockTransport(_dripping(10))) as client:
        with pytest.raises(ResponseTooLarge, match="passed 3 bytes"):
            client.get("https://example.org/endless")


def test_the_sync_reports_a_bounded_response_as_a_named_fetch_failure(no_token, monkeypatch):
    import cairn.sync as sync_module

    monkeypatch.setattr(util_module, "MAX_RESPONSE_BYTES", 3)
    monkeypatch.setattr(sync_module, "_sleep", lambda seconds: None)
    with http_client(transport=httpx.MockTransport(_dripping(10))) as client:
        with pytest.raises(sync_module.SyncError, match=r"fetch failed \[.*passed 3 bytes.*\]") as caught:
            sync_module._fetch("https://example.org/endless", client)
    print(caught.value)


# --- where a response may come from ------------------------------------------------------

REFUSED = {
    "127.0.0.1": "loopback",
    "::1": "IPv6 loopback",
    "10.0.0.5": "RFC 1918",
    "172.16.4.2": "RFC 1918",
    "192.168.1.1": "RFC 1918",
    "169.254.169.254": "link-local, the cloud metadata endpoint",
    "fd00:ec2::254": "unique local, EC2's metadata endpoint over IPv6",
    "fe80::1%eth0": "IPv6 link-local, with a zone",
    "fec0::1": "IPv6 site-local, which Python counts as global",
    "100.64.0.1": "carrier-grade NAT shared space",
    "0.0.0.0": "unspecified, which Linux connects to the local host",
    "::": "IPv6 unspecified",
    "224.0.0.1": "multicast, which Python counts as global",
    "ff0e::1": "IPv6 global-scope multicast, which Python counts as global",
    "255.255.255.255": "broadcast",
    "240.0.0.1": "reserved",
    "::ffff:127.0.0.1": "loopback, IPv4-mapped",
    "::ffff:10.0.0.5": "RFC 1918, IPv4-mapped",
    "::ffff:169.254.169.254": "the metadata endpoint, IPv4-mapped",
    "64:ff9b::a9fe:a9fe": "the metadata endpoint through NAT64",
    "::7f00:1": "loopback, IPv4-compatible",
}

# What the hosts Cairn fetches from resolved to in December 2026.
ALLOWED = {
    "20.250.119.72": "api.github.com",
    "185.199.108.133": "raw.githubusercontent.com and both release-asset CDN hosts",
    "185.199.108.153": "<owner>.github.io",
    "2606:50c0:8000::154": "raw.githubusercontent.com over IPv6",
    "2606:50c0:8000::153": "<owner>.github.io over IPv6",
    "::ffff:185.199.108.133": "raw.githubusercontent.com, IPv4-mapped",
    "64:ff9b::14fa:7748": "api.github.com through NAT64",
}


def _answering(address: str, content: bytes = b"ok"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content, extensions=answered_from(address))
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("address", REFUSED)
def test_an_address_off_the_public_internet_is_refused(no_token, address):
    """Without a host policy, a manifest's `from: url` host could resolve to any of these and
    the syncer would fetch from its own network position and publish what answered."""
    assert not is_public_address(ipaddress.ip_address(address)), REFUSED[address]
    with http_client(transport=_answering(address, b"internal")) as client:
        with pytest.raises(NonPublicAddress, match="not a public address") as caught:
            client.get("https://mirror.example.org/schema.xsd")
    print(f"{REFUSED[address]}: {caught.value}")


@pytest.mark.parametrize("address", ALLOWED)
def test_the_addresses_cairn_fetches_from_are_allowed(no_token, address):
    """The policy must not cost production a single source: IPv6 and the IPv6 spellings of a
    public IPv4 address are public too, though Python files both of those under `::/8`."""
    assert is_public_address(ipaddress.ip_address(address)), ALLOWED[address]
    with http_client(transport=_answering(address)) as client:
        assert client.get(f"{RAW_BASE}/o/r/v1/a.xsd").content == b"ok", ALLOWED[address]


def test_a_redirect_to_the_metadata_endpoint_is_refused_before_its_body_is_read(no_token):
    """A `from: url` host answers 302 to the cloud metadata service. Followed, the instance's
    credentials would be published at a public URL, and for a draft re-fetched every cycle."""
    start = "https://standards.example.org/schema.xsd"
    inward = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/"
    read: list[str] = []

    def secret():
        read.append(inward)
        yield b"credentials"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == start:
            return httpx.Response(302, headers={"Location": inward}, extensions=answered_from())
        return httpx.Response(200, content=secret(), extensions=answered_from("169.254.169.254"))

    with http_client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(NonPublicAddress, match=r"internal answered from 169\.254\.169\.254") as caught:
            client.get(start)
    print(caught.value)
    assert read == [], "the refused response's body was read"


def test_a_response_that_cannot_say_where_it_came_from_is_refused(no_token):
    """Failing closed. If an httpx or httpcore upgrade stopped reporting the peer, waving such
    responses through would switch the policy off while every fetch kept succeeding."""
    unreported = httpx.MockTransport(lambda request: httpx.Response(200, content=b"ok"))
    with http_client(transport=unreported) as client:
        with pytest.raises(NonPublicAddress, match="did not report") as caught:
            client.get(f"{RAW_BASE}/o/r/v1/a.xsd")
    print(caught.value)


class UpstreamClock:
    """Moves only when the upstream spends time, so a slow hop costs exactly what it says."""

    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Upstream(http.server.BaseHTTPRequestHandler):
    """Serves `internal`, except at `/hop/<n>` for n > 0, which redirects to `/hop/<n - 1>`.

    Each request costs the server's `seconds_per_request` on its `clock`, so a slow redirect
    chain over a real socket takes no real time.
    """

    def do_GET(self):
        self.server.clock.now += self.server.seconds_per_request
        hops_left = int(self.path.removeprefix("/hop/")) if self.path.startswith("/hop/") else 0
        if hops_left:
            self.send_response(302)
            self.send_header("Location", f"/hop/{hops_left - 1}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"internal"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(params=["127.0.0.1", "::1"])
def loopback_upstream(request):
    """A real HTTP server on loopback, so the address under judgement comes from a real socket."""
    host = request.param
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    server_class = type("Server", (http.server.ThreadingHTTPServer,), {"address_family": family})
    try:
        server = server_class((host, 0), _Upstream)
    except OSError as exc:
        pytest.skip(f"cannot listen on {host}: {exc}")
    server.clock = UpstreamClock()
    server.seconds_per_request = 0.0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _url(server, path: str = "/a.xsd") -> str:
    host, port = server.server_address[:2]
    return f"http://[{host}]:{port}{path}" if ":" in host else f"http://{host}:{port}{path}"


def test_the_production_transport_refuses_loopback(no_token, loopback_upstream):
    """End to end through the transport `cairn sync` uses. This is also what fails if a
    dependency upgrade stops httpcore reporting the connected address."""
    with http_client() as client:
        with pytest.raises(NonPublicAddress, match="not a public address") as caught:
            client.get(_url(loopback_upstream))
    print(caught.value)


def test_a_public_name_is_judged_by_where_it_connected(no_token, loopback_upstream, monkeypatch):
    """DNS rebinding: a check that looks the name up before connecting gets one answer, and
    the connection's own lookup gets another. Only the connected socket's peer is trusted, so
    whatever the name resolved to for the connection is what gets judged."""
    host, port = loopback_upstream.server_address[:2]
    real_getaddrinfo = socket.getaddrinfo
    lookups: list[str] = []

    def rebinding(name, *args, **kwargs):
        lookups.append(name)
        return real_getaddrinfo(host if name == "standards.example.org" else name, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    with http_client() as client:
        with pytest.raises(NonPublicAddress, match=rf"example\.org answered from {host}") as caught:
            client.get(f"http://standards.example.org:{port}/a.xsd")
    print(caught.value, lookups)
    assert "standards.example.org" in lookups


def test_the_address_policy_is_the_only_seam_a_local_upstream_needs(loopback_upstream):
    """The policy is injectable so a test can fetch from loopback over a real socket, and the
    address it is asked about is the one the socket reports, IPv6 tuple shape included."""
    asked: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []

    def loopback_only(address):
        asked.append(address)
        return address.is_loopback

    transport = _BoundedTransport(httpx.HTTPTransport(), address_allowed=loopback_only)
    with httpx.Client(transport=transport) as client:
        assert client.get(_url(loopback_upstream)).content == b"internal"
    print(asked)
    assert asked == [ipaddress.ip_address(loopback_upstream.server_address[0])]


def test_the_sync_reports_a_refused_address_once_and_never_retries_it(no_token, monkeypatch):
    """A refusal comes back in microseconds, which is exactly what the retry treats as worth
    another try. Retried, the same request would go inward twice more, with backoff between."""
    import cairn.sync as sync_module

    attempts: list[str] = []
    slept: list[float] = []

    def inward(request: httpx.Request) -> httpx.Response:
        attempts.append(str(request.url))
        return httpx.Response(200, content=b"internal", extensions=answered_from("10.0.0.5"))

    monkeypatch.setattr(sync_module, "_sleep", slept.append)
    with http_client(transport=httpx.MockTransport(inward)) as client:
        refused = r"fetch failed \[NonPublicAddress: .*10\.0\.0\.5.*\]"
        with pytest.raises(sync_module.SyncError, match=refused) as caught:
            sync_module._fetch("https://mirror.example.org/schema.xsd", client)
    print(caught.value, attempts, slept)
    assert attempts == ["https://mirror.example.org/schema.xsd"]
    assert slept == []


# --- one budget per fetch, however many redirects ----------------------------------------

def _streamed(*chunks: bytes):
    """A body httpx cannot read ahead of the transport.

    Handed bytes, httpx reads the body while building the Response, so a mock's body never
    passes through the bounds at all. The real transport's bodies always stream.
    """
    return iter(chunks)


def _slow_chain(clock: UpstreamClock, redirects: int, seconds_per_hop: float, body=None):
    """A chain of *redirects* hops, each taking *seconds_per_hop* to answer, then *body()*."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        clock.now += seconds_per_hop
        requested.append(f"{request.url} at {clock.now:.0f}s")
        if len(requested) <= redirects:
            location = {"Location": f"https://slow.example.org/hop-{len(requested)}"}
            return httpx.Response(302, headers=location, content=_streamed(), extensions=answered_from())
        content = body() if body else _streamed(b"ok")
        return httpx.Response(200, content=content, extensions=answered_from())

    return handler, requested


def _bounded(handler, clock) -> httpx.Client:
    transport = _BoundedTransport(httpx.MockTransport(handler), clock=clock)
    return httpx.Client(transport=transport, follow_redirects=True)


def test_a_slow_redirect_chain_is_held_to_one_deadline():
    """The deadline was set per hop, so every redirect restarted the clock: twenty hops each
    just under 300 seconds held the single-threaded loop for over an hour against the five
    minutes the manifest reference promises. Three 120-second hops are 360 seconds."""
    clock = UpstreamClock()
    handler, requested = _slow_chain(clock, redirects=4, seconds_per_hop=120.0)
    with _bounded(handler, clock) as client:
        with pytest.raises(httpx.ReadTimeout, match="longer than 300s") as caught:
            client.get("https://slow.example.org/start")
    print(caught.value, requested)
    assert len(requested) == 3, "a hop was started after the deadline had passed"


def test_the_deadline_covers_the_last_body_too():
    """250 seconds spent reaching the final response leave 50 for its body, not a fresh 300."""
    clock = UpstreamClock()

    def drip():
        for _ in range(5):
            clock.now += 29.0
            yield b"x"

    handler, requested = _slow_chain(clock, redirects=1, seconds_per_hop=125.0, body=drip)
    with _bounded(handler, clock) as client:
        with pytest.raises(httpx.ReadTimeout, match="longer than 300s") as caught:
            client.get("https://slow.example.org/start")
    print(caught.value, requested, f"cut off at {clock.now:.0f}s")
    assert clock.now < 300.0 + 29.0


def test_each_fetch_starts_with_a_budget_of_its_own():
    """The budget belongs to one request. Kept on the client or the transport instead, it
    would run out five minutes into a sync and fail every fetch after that."""
    clock = UpstreamClock()
    handler, requested = _slow_chain(clock, redirects=0, seconds_per_hop=200.0)
    with _bounded(handler, clock) as client:
        for _ in range(3):
            assert client.get("https://slow.example.org/a.xsd").content == b"ok"
    print(requested)


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "streamed"])
def test_a_redirect_chain_shares_one_size_budget(no_token, monkeypatch, declared):
    """Each hop was allowed the full cap, and httpx keeps every redirect's body in the final
    response's history, so a chain could hold the cap in memory once per hop."""
    monkeypatch.setattr(util_module, "MAX_RESPONSE_BYTES", 10)
    start, landing = "https://example.org/moved.pdf", "https://example.org/a.pdf"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == start:
            return httpx.Response(
                302, headers={"Location": landing}, content=_streamed(b"r" * 6), extensions=answered_from()
            )
        body = b"x" * 6 if declared else _streamed(*[b"x"] * 6)
        return httpx.Response(200, content=body, extensions=answered_from())

    refused = "declares 6 bytes" if declared else "passed 10 bytes"
    with http_client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ResponseTooLarge, match=refused) as caught:
            client.get(start)
    print(caught.value)


def test_githubs_longest_redirect_chain_is_still_followed(token):
    """A release asset of a renamed repository: GitHub's 301 to the new name, then its 302
    to the CDN host. The redirect limit has to leave this alone."""
    old = "https://github.com/old-name/r/releases/download/v1/a.pdf"
    renamed = "https://github.com/new-name/r/releases/download/v1/a.pdf"
    cdn = "https://release-assets.githubusercontent.com/github-production-release-asset/1/a.pdf"
    hops = Recorder({old: renamed, renamed: cdn}).fetch(old)
    assert [url for url, _ in hops] == [old, renamed, cdn], hops


def test_a_redirect_chain_past_five_hops_is_refused(no_token):
    """httpx's default of twenty let one fetch make twenty-one requests, each with its own
    connection to set up and response to wait for. Nothing Cairn fetches needs more than two."""
    chain = {f"https://example.org/{n}": f"https://example.org/{n + 1}" for n in range(6)}
    recorder = Recorder(chain)
    with http_client(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(httpx.TooManyRedirects) as caught:
            client.get("https://example.org/0")
    print(caught.value, [url for url, _ in recorder.hops])
    assert len(recorder.hops) == 6, "five redirects are followed, and the sixth is refused"


def test_the_budget_crosses_real_redirect_hops(loopback_upstream):
    """Over a real socket the budget rides through httpcore in the request's extensions, and a
    redirect's empty body still ends in the deadline check that stops the next hop starting."""
    loopback_upstream.seconds_per_request = 120.0
    transport = _BoundedTransport(
        httpx.HTTPTransport(),
        clock=loopback_upstream.clock,
        address_allowed=lambda address: address.is_loopback,
    )
    with httpx.Client(transport=transport, follow_redirects=True) as client:
        with pytest.raises(httpx.ReadTimeout, match="longer than 300s") as caught:
            client.get(_url(loopback_upstream, "/hop/4"))
    print(caught.value, f"at {loopback_upstream.clock.now:.0f}s")
    assert loopback_upstream.clock.now == 360.0, "a hop was started after the deadline had passed"
