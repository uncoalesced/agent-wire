"""Optional stage 4: render in a local headless browser and harvest cf_clearance.

Needs the `stealth` extra (camoufox or playwright). Every render gets a fresh context, so no
cookie or storage carries over between reads; temp files live in WIRE_HOME, not the OS temp dir.
"""

import asyncio
import importlib.util
import os
from pathlib import Path
from urllib.parse import urlsplit

from agent_wire.config import pq_only
from agent_wire.engine.challenge import _HARD
from agent_wire.engine.errors import WireDNSError, WireFetchError
from agent_wire.engine.http_pool import Fetched
from agent_wire.firewall.ssrf_guard import check_resolved, private_allowed

NAV_TIMEOUT_MS = 30_000
SETTLE_MS = 6_000  # extra wait for XHR-rendered pages; never blocks on long-polling sites
CHALLENGE_WAIT_S = 20  # how long a JS challenge may take to clear itself
# context.route never sees what a service worker fetches
_CONTEXT = {"service_workers": "block", "accept_downloads": False}


def browser_env(home: Path) -> dict[str, str]:
    """Point the browser process's temp files at the tmp folder inside WIRE_HOME."""
    tmp = home / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    return {**os.environ, "TMP": str(tmp), "TEMP": str(tmp), "TMPDIR": str(tmp)}


class StealthBrowser:
    def __init__(self, home: Path):
        self.home = home

    @staticmethod
    def available() -> bool:
        if pq_only():  # the browser negotiates for itself, so nothing here could enforce it
            return False
        return bool(importlib.util.find_spec("camoufox") or importlib.util.find_spec("playwright"))

    async def render(self, url: str) -> tuple[Fetched | None, str | None, str | None]:
        if importlib.util.find_spec("camoufox"):
            from camoufox.async_api import AsyncCamoufox

            async with AsyncCamoufox(headless=True, env=browser_env(self.home)) as browser:
                return await _capture(await browser.new_context(**_CONTEXT), url)

        from playwright.async_api import async_playwright

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, env=browser_env(self.home), downloads_path=str(self.home / "tmp")
            )
            try:
                return await _capture(await browser.new_context(**_CONTEXT), url)
            finally:
                await browser.close()


def _domain_match(host: str, domain: str) -> bool:
    d = domain.lstrip(".").lower()
    h = host.lower()
    return h == d or h.endswith("." + d)


async def _still_challenged(page) -> bool:
    html = (await page.content())[:65_536].lower().encode()
    return any(s in html for s in _HARD)


async def _guard(route) -> None:
    """Abort any request (navigation, redirect hop or subresource) aimed at a private address."""
    url = route.request.url
    if url.startswith(("http:", "https:")):
        try:
            await check_resolved(url)
        except WireFetchError:
            await route.abort("blockedbyclient")
            return
    await route.continue_()


_NO_WEBSOCKET = (
    "for (const k of ['WebSocket','WebTransport','RTCPeerConnection'])"
    " { try { Object.defineProperty(window, k, {value: undefined}); } catch (e) {} }"
)


async def _drop_websocket(ws) -> None:
    await ws.close()


async def _capture(context, url: str):
    hops: set[str] = set()

    def note(request) -> None:
        # Redirect hops never reach context.route: collect them, and judge before returning a page.
        if request.redirected_from or request.is_navigation_request():
            hops.add(request.url)

    context.on("request", note)
    await context.route("**/*", _guard)
    if not private_allowed():
        # context.route never sees WebSockets, which would reach inward past the guard: shut them.
        await context.add_init_script(_NO_WEBSOCKET)
        if hasattr(context, "route_web_socket"):
            await context.route_web_socket("**/*", _drop_websocket)
    page = await context.new_page()
    response = await page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
    try:
        await page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:  # noqa: BLE001,S110 - playwright TimeoutError; long-polling never goes idle
        pass
    challenged = False
    for _ in range(CHALLENGE_WAIT_S):
        if not await _still_challenged(page):
            break
        challenged = True
        await asyncio.sleep(1)  # Cloudflare's JS challenge redirects to the page when solved
    html = await page.content()
    for hop in {*hops, page.url}:
        if hop.startswith(("http:", "https:")):
            try:
                await check_resolved(hop)
            except WireDNSError:  # a dead tracker on the page; nothing was read from it
                continue
    ua = await page.evaluate("navigator.userAgent")
    host = urlsplit(url).hostname or ""
    cf = next(
        (
            c["value"]
            for c in await context.cookies()
            if c["name"] == "cf_clearance" and _domain_match(host, c["domain"])
        ),
        None,
    )
    status = response.status if response else 200
    if status in (403, 503) and challenged and not await _still_challenged(page):
        status = 200  # the challenge itself was the 403/503; the page we hold now is real
    headers = {"content-type": "text/html; charset=utf-8"}
    return Fetched(page.url, status, headers, html.encode(), requested=url), cf, ua
