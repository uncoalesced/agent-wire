"""4-stage anti-bot waterfall with per-domain memory of the stage that worked."""

import asyncio
import os
import re
import sys
from collections.abc import Sequence
from urllib.parse import urlsplit

from curl_cffi.requests.exceptions import RequestException

from agent_wire.config import PQ_ONLY_ENV, pq_only
from agent_wire.engine.challenge import is_auth_wall, is_blocked
from agent_wire.engine.errors import WireDNSError, WireFetchError
from agent_wire.engine.http_pool import Fetched, HttpPool, registrable_domain, strip_auth
from agent_wire.firewall.outbound_privacy import should_attach_cookies
from agent_wire.firewall.ssrf_guard import check_url

IMPERSONATE_ROTATION = ("chrome", "safari", "chrome_android")
STAGES = (1, 2, 3, 4)
DEADLINE_ENV, BROWSER_SLOTS_ENV = "WIRE_FETCH_TIMEOUT_S", "WIRE_BROWSER_SLOTS"
PARSE_INLINE = 100_000  # bytes; bigger pages are parsed off the event loop
# A signed or tokenized link must not be handed to an archive.
_SECRET_QUERY = re.compile(
    r"(?:^|&)(?:[\w-]*token|sig|signature|[\w-]*-signature|api_?key|key|secret|password|auth|"
    r"session|sid|code)=",
    re.IGNORECASE,
)
# A name only an internal network answers.
_INTERNAL = re.compile(
    r"^[^.:]+$|\.(?:local|internal|intranet|corp|lan|home|private|localdomain)\.?$", re.IGNORECASE
)


def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


class Waterfall:
    def __init__(self, pool: HttpPool, ledger=None, vault=None, limiter=None, browser=None,
                 anonymous: bool = False):  # fmt: skip
        self.pool = pool
        self.ledger = ledger
        self.vault = vault
        self.limiter = limiter
        self.browser = browser
        self.anonymous = anonymous  # remote mode: nothing the operator saved goes out
        self._browser_slots = asyncio.Semaphore(max(1, int(_env_num(BROWSER_SLOTS_ENV, 2))))

    async def fetch(self, url: str, **kw) -> Fetched:
        """One overall deadline for every stage together (WIRE_FETCH_TIMEOUT_S, default 45 s)."""
        limit = _env_num(DEADLINE_ENV, 45)
        try:
            async with asyncio.timeout(limit):
                return await self._fetch(url, **kw)
        except TimeoutError:
            raise WireFetchError(f"{url}: gave up after {limit:g}s ({DEADLINE_ENV})") from None

    async def _fetch(
        self,
        url: str,
        *,
        channel: str = "web",
        mirrors: Sequence[str] = (),
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        tool: str = "wire_read",
        archive: bool = True,
        browser: bool = True,
        anonymous: bool = False,
        method: str = "GET",
        json_body: dict | None = None,
        allow_private: bool = False,
    ) -> Fetched:
        if not allow_private:
            check_url(url)  # before any stage, so a blocked URL never reaches a mirror or archive
        anonymous = anonymous or self.anonymous
        domain = registrable_domain(urlsplit(url).hostname)
        route = self.ledger.get_route(domain) if self.ledger else None
        # An archived copy is never a reason to skip the live site (0.2.5 remembered stage 3).
        start = route["stage"] if route and route["stage"] != 3 else 1
        if anonymous:  # link probes never carry a saved session, even after a login wall
            cookies = None
        elif cookies is None and self.vault and should_attach_cookies(channel, tool=tool):
            cookies = await self._saved(domain)
        req = {"headers": headers, "method": method, "json_body": json_body,
               "allow_private": allow_private, "anonymous": anonymous}  # fmt: skip

        # Remembered stage first; if it has gone stale, fall back through the rest in order.
        order = [s for s in STAGES if s >= start] + [s for s in STAGES if s < start]
        last: Fetched | None = None
        errors: list[str] = []
        archive_only = False
        for stage in order:
            if archive_only and stage != 3:
                continue
            try:
                f, cf, ua = await self._run(stage, url, domain, route, cookies, mirrors, req,
                                            archive, browser)  # fmt: skip
                if (
                    f is not None
                    and stage <= 2
                    and is_auth_wall(f)
                    and not cookies
                    and not anonymous
                    and self.vault
                    and (cookies := await self._saved(domain))
                ):
                    f, cf, ua = await self._run(stage, url, domain, route, cookies, mirrors,
                                                req, archive, browser)  # fmt: skip
            except RequestException as e:
                errors.append(f"stage {stage}: {type(e).__name__}")
                archive_only = archive_only or isinstance(e, WireDNSError)
                continue
            except Exception as e:
                if stage != 4:
                    raise
                errors.append(f"stage 4: {type(e).__name__}")
                continue
            if f is None:
                continue
            if f.ok and not await self._blocked(f, rendered=stage == 4):
                f.stage = stage
                f.auth = "cookie" if cookies and stage <= 2 else "none"
                if stage != 3:
                    self._remember(domain, stage, cf, ua)
                return f
            last = f
            if f.status in (404, 410, 429):
                archive_only = (
                    True  # gone, or rate-limited (new fingerprints won't help): archive only
                )

        if self.ledger and route and not anonymous:  # it ran without the clearance
            self.ledger.clear_route(domain)
        detail = f"HTTP {last.status}" if last else "; ".join(errors) or "no stage succeeded"
        if pq_only():
            detail += f"; {PQ_ONLY_ENV} refuses a site without post-quantum key exchange"
        raise WireFetchError(f"{url}: all waterfall stages failed ({detail})")

    async def _run(self, stage, url, domain, route, cookies, mirrors, req, archive, browser):
        """Return (response, cf_clearance, user_agent) for one stage, or (None, ...) if skipped."""
        if stage <= 2 and cookies and self.limiter:
            await self.limiter.wait(domain)  # pace only the user's own sessions
        if stage == 1:
            return await self._get(url, cookies, None, req), None, None
        if stage == 2:
            hdrs = dict(req["headers"] or {})
            cf, ua = (route["cf_clearance"], route["user_agent"]) if route else (None, None)
            clearance = None if req["anonymous"] else cf
            if clearance and ua:
                hdrs["User-Agent"] = ua
            f = None
            for profile in IMPERSONATE_ROTATION:
                f = await self._get(url, cookies, profile, {**req, "headers": hdrs}, clearance)
                if (f.ok and not await self._blocked(f)) or f.status in (404, 410, 429):
                    break
            return f, cf, ua  # keep the clearance: remembering the stage rewrites the route
        if stage == 3:  # never send the user's cookies to mirrors or archives
            for mirror in mirrors:
                try:
                    f = await self.pool.get(mirror, headers=strip_auth(req["headers"]),
                                            impersonate="chrome")  # fmt: skip
                except (RequestException, WireFetchError):
                    continue
                if f.ok and not await self._blocked(f):
                    return f, None, None
            return (await self._wayback(url) if archive else None), None, None
        if stage == 4 and browser and self.browser and self.browser.available():
            async with self._browser_slots:
                return await self.browser.render(url)
        return None, None, None

    async def _saved(self, domain: str) -> dict[str, str] | None:
        """The saved session for a site. An unreadable vault must not take public reads down."""
        try:
            return await self.vault.cookies_for(domain) or None
        except Exception as e:  # noqa: BLE001 - wrong key, truncated file, locked disk
            print(f"agent-wire: the login vault is unreadable ({type(e).__name__}); reading "
                  "without it", file=sys.stderr)  # fmt: skip
            return None

    @staticmethod
    async def _blocked(f: Fetched, rendered: bool = False) -> bool:
        if f.blocked is None:
            if len(f.content) > PARSE_INLINE:
                f.blocked = await asyncio.to_thread(is_blocked, f, rendered=rendered)
            else:
                f.blocked = is_blocked(f, rendered=rendered)
        return f.blocked

    async def _get(self, url, cookies, impersonate, req, clearance=None) -> Fetched:
        extra = {"clearance": clearance} if clearance else {}
        return await self.pool.get(
            url,
            headers=req["headers"],
            cookies=cookies,
            impersonate=impersonate,
            method=req["method"],
            json_body=req["json_body"],
            allow_private=req["allow_private"],
            **extra,
        )

    async def _wayback(self, url: str) -> Fetched | None:
        snapshot = await wayback_snapshot(self.pool, url)
        try:
            return await self.pool.get(snapshot, impersonate=None) if snapshot else None
        except WireFetchError:  # refused or oversized: keep the live site's own answer
            return None

    def _remember(self, domain: str, stage: int, cf: str | None, ua: str | None) -> None:
        if not self.ledger:
            return
        # A browser that harvested cf_clearance lets later requests run at stage-2 speed.
        self.ledger.set_winning_stage(domain, 2 if cf else stage, cf_clearance=cf, user_agent=ua)


def archivable(url: str) -> bool:
    """Whether the address itself may be shown to an archive: no secret in it, no password, not
    a name from inside somebody's network."""
    parts = urlsplit(url)
    secret = _SECRET_QUERY.search(parts.query) or _SECRET_QUERY.search(parts.fragment)
    return not (secret or "@" in parts.netloc or _INTERNAL.search(parts.hostname or ""))


async def wayback_snapshot(pool: HttpPool, url: str) -> str | None:
    """Raw (`id_`) URL of the closest Wayback Machine snapshot, if any."""
    if not archivable(url):
        return None
    try:
        f = await pool.get(
            "https://archive.org/wayback/available", params={"url": url}, impersonate=None
        )
        closest = f.json().get("archived_snapshots", {}).get("closest") if f.ok else None
    except (RequestException, WireFetchError, ValueError):  # a policy may refuse archive.org
        return None
    if not closest or not closest.get("available"):
        return None
    return f"https://web.archive.org/web/{closest['timestamp']}id_/{url}"
