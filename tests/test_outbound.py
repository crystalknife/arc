"""Addresses typed in by customers must not lead into ARC's own network."""

import asyncio

import httpx
import pytest

from arc.security.outbound import check_outbound_url, outbound_client


@pytest.fixture(autouse=True)
def public_only(monkeypatch):
    monkeypatch.delenv("ALLOW_PRIVATE_NETWORK_URLS", raising=False)


@pytest.fixture
def sent(monkeypatch):
    """Requests that got past the check. Nothing leaves the test."""
    requests = []

    async def record(self, request):
        requests.append(request)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", record)
    return requests


def resolve_to(monkeypatch, *addresses):
    async def getaddrinfo(self, host, port, **kwargs):
        return [(2, 1, 6, "", (address, port)) for address in addresses]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/",
        "ftp://example.com/",
        "https://",
        "https://user:pass@example.com/",
        "https://@example.com/",
        "https://example.com:99999/",
        "https://exa mple.com/",
        "https://[::1/",
        "example.com",
        "",
    ],
)
def test_a_bad_address_is_refused_before_it_is_saved(url):
    with pytest.raises(ValueError):
        check_outbound_url(url)


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1"]
    + ["::1", "fd00::1", "fe80::1%eth0", "::ffff:127.0.0.1"],
)
async def test_a_name_that_leads_inside_is_refused(monkeypatch, sent, address):
    resolve_to(monkeypatch, "8.8.8.8", address)  # one bad answer among good ones is enough
    async with outbound_client() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://customer.example/hook")
    assert sent == []


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "169.254.169.254", "2130706433", "0x7f.1"])
async def test_an_internal_address_written_as_a_number_is_refused(sent, host):
    async with outbound_client() as client:
        with pytest.raises(httpx.HTTPError):
            await client.get(f"https://{host}/")
    assert sent == []


async def test_it_connects_to_the_address_it_checked(monkeypatch, sent):
    resolve_to(monkeypatch, "8.8.8.8")
    async with outbound_client() as client:
        await client.post("https://customer.example:8443/hook?a=1", content=b"{}")
    (request,) = sent
    assert str(request.url) == "https://8.8.8.8:8443/hook?a=1"
    assert request.headers["host"] == "customer.example:8443"
    assert request.extensions["sni_hostname"] == "customer.example"


async def test_private_addresses_only_when_the_installation_allows_them(monkeypatch, sent):
    monkeypatch.setenv("ALLOW_PRIVATE_NETWORK_URLS", "true")
    async with outbound_client() as client:
        await client.get("http://127.0.0.1:9000/")
    assert str(sent[0].url) == "http://127.0.0.1:9000/"
