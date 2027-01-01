"""Fetch errors shared by the engine and the firewall (kept here so neither imports the other)."""

from curl_cffi.requests.exceptions import RequestException


class WireFetchError(Exception):
    pass


class WireBlockedError(WireFetchError):
    """The target is a private / internal address or not an http(s) URL; nothing was sent."""


class WireDNSError(WireFetchError, RequestException):
    """The name does not resolve here, so nothing was sent: curl must not look it up again and
    get an address nobody checked. Handled like any other connection failure."""
