"""Persistent curl_cffi connection pool with browser TLS / HTTP2 fingerprints."""

import asyncio
import codecs
import ipaddress
import os
import re
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.message import Message
from http.cookiejar import CookieJar
from urllib.parse import urljoin, urlsplit, urlunsplit

from curl_cffi import CurlOpt, CurlSslVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import Timeout

from agent_wire import __version__
from agent_wire.config import pq_only
from agent_wire.engine.errors import WireFetchError
from agent_wire.firewall.outbound_privacy import check_request, loads
from agent_wire.firewall.ssrf_guard import ascii_url, check_policy, check_resolved

DEFAULT_TIMEOUT = 12  # a stalled stage should fail fast and let the waterfall escalate
OVERALL_FACTOR = 4  # a whole request, redirects and body included, gets this many timeouts
USER_AGENT = f"agent-wire/{__version__} (+https://github.com/uncoalesced/agent-wire)"
MAX_REDIRECTS = 8
MAX_COOKIE_REDIRECTS = 5
PQ_GROUP = "X25519MLKEM768"
_CLASSICAL_PROFILES = frozenset({None, "chrome_android"})  # curl_cffi gives these X25519 only
MAX_WARM_HOSTS = 32  # connections kept open per pool
REDIRECTS = frozenset({301, 302, 303, 307, 308})
MAX_BODY_ENV = "WIRE_MAX_BODY_MB"
DEFAULT_MAX_BODY_MB = 20
_AUTH_HEADERS = frozenset({"authorization", "x-api-key"})
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,99}")
_CHARSET = re.compile(
    r"utf-(?:8|16|32)(?:-sig|-[bl]e)?|ascii|iso8859-\d+|cp(?:125\d|866|874|932|949|950)|koi8-[ru]"
    r"|mac-(?:roman|cyrillic)|(?:shift_ji|euc_ji)s(?:_2004|x0213)?|euc_(?:jp|kr)|iso2022_jp"
    r"|gb2312|gbk|gb18030|big5(?:hkscs)?|tis-620|johab"
)
_SECOND_LEVEL = frozenset(
    {"co", "com", "org", "net", "ac", "gov", "edu", "or", "ne", "go", "gob", "gouv"}
)


def registrable_domain(host: str | None) -> str:
    """The site a host belongs to: cookies, tokens and routes are shared inside it, never across."""
    # shortcut: "co.uk"-style suffixes by pattern instead of the Public Suffix List, so customers of
    # a shared host (github.io, vercel.app) group together; upgrade if logins there are needed.
    name = (host or "").lower().rstrip(".")
    try:
        return str(ipaddress.ip_address(name))  # an address is its own site
    except ValueError:
        labels = name.split(".")
    country_suffix = len(labels[-1]) == 2 and labels[-2:-1] and labels[-2] in _SECOND_LEVEL
    return ".".join(labels[-3 if country_suffix else -2 :])


def max_body_bytes() -> int:
    try:
        mb = float(os.environ.get(MAX_BODY_ENV) or DEFAULT_MAX_BODY_MB)
    except ValueError:
        mb = DEFAULT_MAX_BODY_MB
    return int(max(mb, 0.001) * 1024 * 1024)


def strip_auth(headers: dict[str, str] | None) -> dict[str, str]:
    """Credentials headers never travel to another site, a mirror or an archive."""
    return {k: v for k, v in (headers or {}).items() if k.lower() not in _AUTH_HEADERS}


@dataclass
class Fetched:
    url: str
    status: int
    headers: dict[str, str]
    content: bytes
    requested: str = ""
    stage: int = 1
    auth: str = "none"
    blocked: bool | None = None  # the waterfall's challenge verdict, so a page is parsed once

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def content_type(self) -> str:
        """`type/subtype`, or "" when none was sent or it makes no sense: then the body decides."""
        sent = self.headers.get("content-type", "").split(";")[0].strip().lower()
        m = _MEDIA_TYPE.match(sent)  # "text/html charset=utf-8" and "text/html, text/html" occur
        return m[0] if m else ""

    @property
    def text(self) -> str:
        msg = Message()
        msg["content-type"] = self.headers.get("content-type", "")
        try:
            charset = codecs.lookup(str(msg.get_param("charset") or "utf-8")).name
        except (LookupError, ValueError):
            charset = ""
        # Python also knows codecs no browser does, and punycode takes seconds on a small page.
        return self.content.decode(charset if _CHARSET.fullmatch(charset) else "utf-8", "replace")

    def json(self):
        return loads(self.content)


def _secured(url: str) -> str:
    """https for a request that carries a credential; a site without it fails instead of leaking."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "http":
        return url
    return urlunsplit(parts._replace(scheme="https", netloc=parts.netloc.removesuffix(":80")))


def _has_auth(headers: dict[str, str] | None) -> bool:
    return any(k.lower() in _AUTH_HEADERS for k in headers or {})


class _Warm:
    """One open session to one host, pinned to addresses the SSRF guard checked."""

    def __init__(self, session: AsyncSession, ips: frozenset[str]):
        self.session, self.ips = session, ips
        self.busy = 0
        self.retired = False


@dataclass
class Scope:
    """What the requests of one remote caller's tool call may share with each other: cookies, and
    the channels that remember having them. Nobody else sees it."""

    jars: dict[str | None, CookieJar] = field(default_factory=dict)
    channels: dict = field(default_factory=dict)


scope: ContextVar[Scope | None] = ContextVar("wire_scope", default=None)


class HttpPool:
    """Warm sessions for anonymous traffic: one per fingerprint and host, sharing a cookie jar per
    fingerprint (sites that set a cookie on a first visit expect it on the next).

    Requests with the user's cookies get a throwaway jar, so session cookies (and anything the site
    sets in reply) never end up in the shared anonymous jars.
    """

    def __init__(self, timeout: float = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self._sessions: dict[tuple, AsyncSession] = {}
        self._jars: dict[str | None, CookieJar] = {}
        self._warm: OrderedDict[tuple, _Warm] = OrderedDict()

    def _session(self, impersonate: str | None) -> AsyncSession:
        jar = self._jar(impersonate)
        if (key := (impersonate, id(jar))) not in self._sessions:
            self._sessions[key] = _open(impersonate, jar)
        return self._sessions[key]

    def _jar(self, impersonate: str | None) -> CookieJar:
        mine = scope.get()
        return (self._jars if mine is None else mine.jars).setdefault(impersonate, CookieJar())

    @asynccontextmanager
    async def isolated(self):
        """Run one tool call with its own cookies and connections, and drop them afterwards."""
        mine = Scope()
        token = scope.set(mine)
        try:
            yield
        finally:
            scope.reset(token)
            jars = {id(j) for j in mine.jars.values()}
            for key in [k for k in self._sessions if k[1] in jars]:
                await self._sessions.pop(key).close()
            for key in [k for k in self._warm if k[1] in jars]:
                await self._retire(self._warm.pop(key))

    async def close(self) -> None:
        for s in (*self._sessions.values(), *(w.session for w in self._warm.values())):
            await s.close()
        self._sessions.clear()
        self._warm.clear()

    @asynccontextmanager
    async def _lease(self, impersonate: str | None, pin: str | None):
        """A session for one hop. A warm one is reused while its host still resolves to an address
        it was pinned to; no session is closed while another request is using it."""
        if not pin:
            yield self._session(impersonate)
            return
        host, port, addresses = pin.split(":", 2)
        jar = self._jar(impersonate)
        ips, key = frozenset(addresses.split(",")), (impersonate, id(jar), host, port)
        warm, stale = self._warm.get(key), []
        if warm is None or not warm.ips & ips:
            stale += [warm] if warm else []
            warm = self._warm[key] = _Warm(_open(impersonate, jar, pin), ips)
        self._warm.move_to_end(key)
        while len(self._warm) > MAX_WARM_HOSTS:
            stale.append(self._warm.popitem(last=False)[1])
        warm.busy += 1  # all of the above without an await, so two requests can't open two
        try:
            for old in stale:
                await self._retire(old)
            yield warm.session
        finally:
            warm.busy -= 1
            if warm.retired and not warm.busy:
                await warm.session.close()

    @staticmethod
    async def _retire(warm: _Warm) -> None:
        warm.retired = True
        if not warm.busy:
            await warm.session.close()

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        clearance: str | None = None,
        impersonate: str | None = "chrome",
        params: dict | None = None,
        timeout: float | None = None,
        method: str = "GET",
        json_body: dict | None = None,
        data: dict | None = None,
        multipart=None,
        allow_private: bool = False,
        follow: bool = True,
        max_bytes: int | None = None,
    ) -> Fetched:
        """`allow_private` is only for endpoints the user configured (SearXNG, webhooks).
        `clearance` is a site's anti-bot cookie: sent to that site only, and not a login."""
        check_request(method, url, authenticated=bool(cookies))
        hdrs = dict(headers or {})
        if impersonate is None:
            hdrs.setdefault("User-Agent", USER_AGENT)
        timeout = timeout or self.timeout
        kwargs = {
            "headers": hdrs,
            "params": params,
            "json": json_body,
            "data": data,
            "multipart": multipart,
            "timeout": timeout,
        }
        lease = self._lease
        if cookies or clearance:
            jar = CookieJar()

            @asynccontextmanager
            async def lease(impersonate, pin):
                async with _open(impersonate, jar, pin) as s:
                    yield s

        try:
            async with asyncio.timeout(timeout * OVERALL_FACTOR):
                return await _follow(
                    lease, impersonate, method, url, kwargs, cookies=cookies, clearance=clearance,
                    allow_private=allow_private, hops=None if follow else 0,
                    cap=max_bytes or max_body_bytes())  # fmt: skip
        except TimeoutError:
            raise Timeout(f"{url}: no complete answer in {timeout * OVERALL_FACTOR:g}s") from None


def _open(impersonate: str | None, jar: CookieJar, pin: str | None = None) -> AsyncSession:
    s = AsyncSession(impersonate=impersonate)
    s.cookies = jar  # a CookieJar is kept by reference, so sessions given the same one share it
    s.curl_options = tls_options(impersonate) | ({CurlOpt.RESOLVE: [pin]} if pin else {})
    return s


def tls_options(impersonate: str | None = None) -> dict:
    """Post-quantum key exchange (RFC 10024), so traffic recorded today can't be read by a quantum
    computer later. A site without it falls back to X25519, unless WIRE_PQ_ONLY refuses that."""
    if pq_only():  # TLS 1.2 has no post-quantum key exchange, so it is out too
        return {CurlOpt.SSL_EC_CURVES: PQ_GROUP, CurlOpt.SSLVERSION: CurlSslVersion.TLSv1_3}
    if impersonate in _CLASSICAL_PROFILES:
        return {CurlOpt.SSL_EC_CURVES: f"{PQ_GROUP}:X25519:P-256:P-384"}
    return {}  # the browser profile already offers it, in that browser's own order


async def _abort(r) -> None:
    """Drop a response now. Its aclose() would wait for the server to finish sending."""
    if (task := getattr(r, "astream_task", None)) is not None:
        r.quit_now.set()
        task.cancel()
        await asyncio.wait([task])
    elif hasattr(r, "aclose"):
        await r.aclose()


async def _read(r, cap: int) -> bytes:
    """The body, stopping (and erroring) once it passes the size cap; decoded bytes are counted."""
    too_big = WireFetchError(f"{r.url}: response larger than {cap >> 20} MB ({MAX_BODY_ENV})")
    if not hasattr(r, "aiter_content"):
        if len(r.content) > cap:
            raise too_big
        return r.content
    chunks, size = [], 0
    try:
        declared = r.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > cap and not r.headers.get("content-encoding"):
            raise too_big
        async for chunk in r.aiter_content():
            size += len(chunk)
            if size > cap:
                raise too_big
            chunks.append(chunk)
    except BaseException:
        await _abort(r)
        raise
    return b"".join(chunks)


async def _follow(lease, impersonate, method, url, kwargs, *, cookies, clearance, allow_private,
                  hops, cap) -> Fetched:  # fmt: skip
    """Follow redirects by hand so every hop is re-checked by the SSRF guard and, with cookies,
    by the privacy jail; cookies never follow a redirect onto another site or down to http, and
    credentials headers never leave the site they were meant for. Each hop connects to the
    addresses the guard just checked, over https when it carries a credential."""
    if hops is None:
        hops = MAX_COOKIE_REDIRECTS if cookies else MAX_REDIRECTS
    site = registrable_domain(urlsplit(url).hostname)
    current = url
    for hop in range(hops + 1):
        private = cookies or clearance or _has_auth(kwargs["headers"])
        if not allow_private and (private or pq_only()):
            current = _secured(current)
        if allow_private:
            check_policy(current)
        pin = None if allow_private else await check_resolved(current)
        current = ascii_url(current)
        jar = dict(cookies or {})
        if clearance and registrable_domain(urlsplit(current).hostname) == site:
            jar["cf_clearance"] = clearance
        async with lease(impersonate, pin) as s:
            r = await s.request(method, current, cookies=jar or None, allow_redirects=False,
                                stream=True, **kwargs)  # fmt: skip
            location = r.headers.get("location")
            if r.status_code not in REDIRECTS or not location or hop == hops:
                return _wrap(r, url, await _read(r, cap))
            await _abort(r)
        nxt = urljoin(current, location)
        here, there = urlsplit(current), urlsplit(nxt)
        if cookies:
            if registrable_domain(there.hostname) != site:
                return _wrap(r, url, b"")  # cross-site redirect: stop rather than leak cookies
            if here.scheme == "https" and there.scheme == "http":
                return _wrap(r, url, b"")  # never put session cookies on a plaintext hop
            check_request(method, nxt, authenticated=True)
        if registrable_domain(there.hostname) != registrable_domain(here.hostname):
            kwargs = {**kwargs, "headers": strip_auth(kwargs.get("headers"))}
        if r.status_code == 303 or (r.status_code in (301, 302) and method.upper() == "POST"):
            method = "GET"  # what browsers and curl do: the body is not re-sent
            kwargs = {**kwargs, "json": None, "data": None, "multipart": None}
        current, kwargs["params"] = nxt, None


def _wrap(r, requested: str, body: bytes) -> Fetched:
    headers = {k.lower(): v for k, v in r.headers.items()}
    return Fetched(str(r.url), r.status_code, headers, body, requested=requested)
