"""Requests to an address a customer typed in, such as a webhook receiver or an identity provider.

Without this, a customer could make ARC read what only its own network can reach: the database, or
the metadata service of a cloud machine. Fixed provider hosts have their own list (``targets.py``).
"""

import asyncio
import ipaddress
import os
import socket
from urllib.parse import urlsplit

import httpx


def _private_allowed() -> bool:
    """For development, or an identity provider inside the installation's own network."""
    return os.getenv("ALLOW_PRIVATE_NETWORK_URLS", "").lower() == "true"


def check_outbound_url(url: str) -> str:
    """The checks that need no network. Raises ``ValueError`` with a message for the person."""
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port  # an impossible port raises here
    except ValueError as exc:
        raise ValueError("This is not a valid address.") from exc
    if parts.scheme != "https" and not (parts.scheme == "http" and _private_allowed()):
        raise ValueError("The address must start with https://")
    if not host or any(c.isspace() or not c.isprintable() for c in url):
        raise ValueError("This is not a valid address.")
    if parts.username is not None or parts.password is not None:
        raise ValueError("The address must not contain a user name or password.")
    return url


class _PublicOnlyTransport(httpx.AsyncHTTPTransport):
    """Connects to the very IP address it checked, so a second DNS answer cannot swap it."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            check_outbound_url(str(request.url))
        except ValueError as exc:
            raise httpx.UnsupportedProtocol(str(exc), request=request) from exc
        if _private_allowed():
            return await super().handle_async_request(request)
        host = request.url.host
        try:
            found = await asyncio.get_running_loop().getaddrinfo(
                host, request.url.port or 443, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            raise httpx.ConnectError("The host was not found", request=request) from exc
        addresses = [ipaddress.ip_address(entry[4][0].split("%")[0]) for entry in found]
        if not addresses or any(not a.is_global or a.is_multicast for a in addresses):
            raise httpx.ConnectError("The address is not on the public internet", request=request)
        # The Host header already holds the name; the certificate is checked against it too.
        request.extensions = {**request.extensions, "sni_hostname": host}
        request.url = request.url.copy_with(host=str(addresses[0]))
        return await super().handle_async_request(request)


def outbound_client(timeout: float = 10.0) -> httpx.AsyncClient:
    """Follows no redirects and ignores proxy settings, which would both go around the check."""
    return httpx.AsyncClient(
        transport=_PublicOnlyTransport(), timeout=timeout, follow_redirects=False, trust_env=False
    )
