"""What the shared HTTP client sends and what it will accept back.

Which requests carry the GitHub token, on every hop of every redirect chain; and the bounds on
one response, so no upstream can hold the single-threaded sync loop.

The token only raises GitHub's rate limits, but it is a credential, and a manifest names its
`from: url` hosts freely. So the rule is checked from the wire's point of view, through a transport that
records each hop's headers, rather than by inspecting the client's configuration.
"""

from __future__ import annotations

import httpx
import pytest

import cairn.util as util_module
from cairn.util import API_BASE, RAW_BASE, USER_AGENT, ResponseTooLarge, _BoundedTransport, http_client

TOKEN = "test-token-value"
BEARER = f"Bearer {TOKEN}"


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
            return httpx.Response(302, headers={"Location": self.redirects[url]})
        return httpx.Response(200, content=b"ok")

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
        return httpx.Response(200, content=(b"x" for _ in range(chunks)))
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
        return httpx.Response(200, headers={"Content-Length": str(util_module.MAX_RESPONSE_BYTES + 1)}, content=b"")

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
