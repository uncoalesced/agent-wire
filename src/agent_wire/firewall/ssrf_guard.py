"""SSRF guard: agent-supplied URLs never reach loopback, LAN, link-local (cloud metadata),
unique-local, multicast or unspecified addresses, or a non-web scheme.

`check_url` is the cheap static pass (scheme, literal IPs in every form, localhost names) for
entry points; `check_resolved` adds a DNS lookup and runs before every request and redirect hop.
Users who read their own intranet on purpose set WIRE_ALLOW_PRIVATE=1.
"""

import asyncio
import ipaddress
import os
import re
import socket
import unicodedata
from urllib.parse import unquote, urlsplit, urlunsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

from agent_wire.engine.errors import WireBlockedError, WireDNSError
from agent_wire.shield import events as ev

ALLOW_ENV = "WIRE_ALLOW_PRIVATE"
SCHEMES = frozenset({"http", "https"})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_PART = re.compile(r"0x[0-9a-f]*|\d+", re.IGNORECASE)
_BAD_NETLOC = frozenset("\\ \t\r\n")  # parser differentials between urlsplit and curl

IP = ipaddress.IPv4Address | ipaddress.IPv6Address


def private_allowed() -> bool:
    return os.environ.get(ALLOW_ENV) == "1"


def is_blocked_ip(ip: IP) -> bool:
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return is_blocked_ip(embedded)
    return not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_unspecified


def _legacy_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """inet_aton forms that curl and OS resolvers accept: 2130706433, 0x7f.1, 0177.0.0.1, 127.1."""
    parts = host.split(".")
    if not 1 <= len(parts) <= 4 or not all(_PART.fullmatch(p) for p in parts):
        return None
    try:
        nums = [int(p[2:] or "0", 16) if p[:2].lower() == "0x"
                else int(p, 8) if len(p) > 1 and p[0] == "0" else int(p) for p in parts]  # fmt: skip
    except ValueError:  # 08, 09: not an address, so the name goes to DNS like any other
        return None
    *head, last = nums
    if any(n > 255 for n in head) or last >= 1 << 8 * (5 - len(nums)):
        return None
    value = last
    for i, n in enumerate(head):
        value |= n << 8 * (3 - i)
    return ipaddress.IPv4Address(value)


def decode_host(host: str) -> str:
    """Percent-decode a host until stable: libcurl decodes it, so the guard must see that name."""
    for _ in range(8):
        decoded = unquote(host)
        if decoded == host:
            break
        host = decoded
    return host


def literal_ip(host: str) -> IP | None:
    h = decode_host(host).split("%", 1)[0].rstrip(".")  # drop an IPv6 zone id and a trailing dot
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        return _legacy_ipv4(h)


def _private(url: str, ip: IP | None = None) -> WireBlockedError:
    where = f" ({ip})" if ip else ""
    ev.record("outbound", "private-address", ev.T2, f"request to a private address{where}",
              ev.REFUSED, url=url)  # fmt: skip
    return WireBlockedError(
        f"{url}: blocked: private address{where}; set {ALLOW_ENV}=1 to read your own network"
    )


def ascii_host(host: str) -> str:
    """A host in punycode. Full-width and ideographic spellings fold to the plain name."""
    if host.isascii():
        return host
    labels = unicodedata.normalize("NFKC", host).lower().replace("\u3002", ".").split(".")
    return ".".join(
        x if x.isascii() else "xn--" + x.encode("punycode").decode("ascii") for x in labels
    )


def ascii_url(url: str) -> str:
    """The URL with its host in punycode, so the guard, the policy, DNS and curl see one name."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host.isascii():
        return url
    try:
        name = ascii_host(host)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:  # UnicodeError included
        raise WireBlockedError(f"{url}: blocked: malformed URL") from None
    userinfo, at, _ = parts.netloc.rpartition("@")
    return urlunsplit(parts._replace(netloc=f"{userinfo}{at}{name}{port}"))


_url_policy = None  # an operator's allow/deny gate (enterprise.governor), run on every checked URL


def set_url_policy(gate) -> None:
    global _url_policy
    _url_policy = gate


def check_policy(url: str) -> None:
    """The operator's gate alone, for endpoints the user configured, which may be private."""
    if _url_policy is not None:
        _url_policy(ascii_url(url))


def check_url(url: str) -> None:
    """Raise WireBlockedError for a non-http(s) URL or a host that is plainly private. No DNS."""
    try:
        url = ascii_url(url)
        parts = urlsplit(url)
    except ValueError:
        raise WireBlockedError(f"{url}: blocked: malformed URL") from None
    if parts.scheme.lower() not in SCHEMES:
        ev.record("outbound", "non-web-scheme", ev.T2, "not an http(s) address",
                  ev.REFUSED, url=url)  # fmt: skip
        raise WireBlockedError(f"{url}: blocked: only http(s) URLs are read")
    host = parts.hostname
    if not host or _BAD_NETLOC.intersection(parts.netloc):
        raise WireBlockedError(f"{url}: blocked: malformed URL")
    if _url_policy is not None:
        _url_policy(url)
    if private_allowed():
        return
    name = decode_host(host).lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        raise _private(url)
    ip = literal_ip(host)
    if ip is not None and is_blocked_ip(ip):
        raise _private(url, ip)
    if ip is None and "%" in host:  # an encoded name is never a real host
        raise WireBlockedError(f"{url}: blocked: malformed URL")


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _proxied(scheme: str, host: str) -> bool:
    """Whether curl hands this host to a proxy, so that the proxy and not curl looks it up."""
    env = getproxies_environment()
    # curl reads http_proxy in lower case only; where that matters, HTTP_PROXY does not count
    own = os.environ.get("http_proxy") if scheme == "http" else env.get(scheme)
    return bool(own or env.get("all")) and not proxy_bypass_environment(host, env)


async def check_resolved(url: str) -> str | None:
    """`check_url`, then refuse if any address the host resolves to is private.

    Returns a curl `resolve` entry ("host:port:ip,...") pinning the connection to the addresses
    just validated, so a DNS-rebinding server cannot answer differently when curl connects. None
    when there is nothing to pin (literal IP, or private access allowed). A name that does not
    resolve raises WireDNSError, unless a proxy is configured: there the proxy does the lookup.
    """
    check_url(url)
    url = ascii_url(url)
    if private_allowed():
        return None
    parts = urlsplit(url)
    host = parts.hostname
    if literal_ip(host) is not None:
        return None
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        raise WireBlockedError(f"{url}: blocked: malformed URL") from None
    try:
        addresses = await _resolve(host, port)
    except (OSError, UnicodeError):
        if _proxied(parts.scheme.lower(), host):
            return None
        raise WireDNSError(f"{host}: the name does not resolve") from None
    ips = []
    for address in addresses:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
        if is_blocked_ip(ip):
            raise _private(url, ip)
        ips.append(f"[{ip}]" if ip.version == 6 else str(ip))
    if not ips:
        raise WireDNSError(f"{host}: the name does not resolve")
    return f"{host}:{port}:{','.join(dict.fromkeys(ips))}"
