"""Concurrent meta-search: DuckDuckGo + Brave (+ SearXNG / Exa when configured), consensus-ranked."""

import asyncio
import os
from urllib.parse import parse_qs, quote_plus, urlsplit

from selectolax.lexbor import LexborHTMLParser

from agent_wire.channels.base import Channel
from agent_wire.engine.waterfall import WireFetchError
from agent_wire.firewall.outbound_privacy import parse_json, scrub
from agent_wire.models import WireSearchHit

ENGINE_TIMEOUT_S = 8


def url_key(url: str) -> str:
    try:
        p = urlsplit(url)
    except ValueError:  # http://[abc: still one hit, just not a mergeable one
        return url
    host = (p.hostname or "").removeprefix("www.")
    return f"{host}{p.path.rstrip('/')}{'?' + p.query if p.query else ''}"


def parse_ddg_html(html: str) -> list[WireSearchHit]:
    hits = []
    for res in LexborHTMLParser(html).css("div.result"):
        if "result--ad" in (res.attributes.get("class") or ""):
            continue
        a = res.css_first("a.result__a")
        if not a:
            continue
        href = a.attributes.get("href") or ""
        if "uddg=" in href:
            href = parse_qs(urlsplit(href).query).get("uddg", [href])[0]
        if not href.startswith("http"):
            continue
        snip = res.css_first(".result__snippet")
        hits.append(WireSearchHit(url=href, title=a.text(separator=" ", strip=True),
                                  snippet=snip.text(separator=" ", strip=True) if snip else "", source="ddg"))  # fmt: skip
    return hits


def parse_ddg_lite(html: str) -> list[WireSearchHit]:
    tree = LexborHTMLParser(html)
    links = tree.css("a.result-link")
    snippets = tree.css("td.result-snippet")
    hits = []
    for i, a in enumerate(links):
        href = a.attributes.get("href") or ""
        if "uddg=" in href:
            href = parse_qs(urlsplit(href).query).get("uddg", [href])[0]
        if href.startswith("http"):
            snip = snippets[i].text(separator=" ", strip=True) if i < len(snippets) else ""
            hits.append(
                WireSearchHit(
                    url=href, title=a.text(separator=" ", strip=True), snippet=snip, source="ddg"
                )
            )
    return hits


def parse_brave(html: str) -> list[WireSearchHit]:
    hits = []
    for res in LexborHTMLParser(html).css('div.snippet[data-type="web"], #results .snippet'):
        a = res.css_first("a[href]")  # the result's own link; later ones are sub-links
        if not a or not (a.attributes["href"] or "").startswith("http"):
            continue
        title = res.css_first(".title, .snippet-title, .search-snippet-title")
        desc = res.css_first(".snippet-description, .generic-snippet .content, .snippet-content")
        hits.append(
            WireSearchHit(
                url=a.attributes["href"],
                title=(title or a).text(separator=" ", strip=True),
                snippet=desc.text(separator=" ", strip=True) if desc else "",
                source="brave",
            )
        )
    return hits


def fuse(result_lists: list[list[WireSearchHit]], limit: int) -> list[WireSearchHit]:
    """Reciprocal-rank consensus: a URL several engines agree on beats one engine's #1."""
    merged: dict[str, WireSearchHit] = {}
    for hits in result_lists:
        seen = set()
        for rank, h in enumerate(hits):
            key = url_key(h.url)
            if key in seen:
                continue
            seen.add(key)
            if key in merged:
                m = merged[key]
                m.rank_score += 1 / (rank + 1)
                if h.source not in m.source.split("+"):
                    m.source += f"+{h.source}"
                if len(h.snippet) > len(m.snippet):
                    m.snippet = h.snippet
            else:
                merged[key] = h.model_copy(update={"rank_score": 1 / (rank + 1)})
    return sorted(merged.values(), key=lambda h: -h.rank_score)[:limit]


class SearchChannel(Channel):
    name = "search"

    async def _html(self, url: str) -> str:
        f = await self.fetch(url, archive=False, browser=False)
        return f.text

    async def _ddg(self, query: str) -> list[WireSearchHit]:
        blocked = None
        for url, parse in (("https://html.duckduckgo.com/html/", parse_ddg_html),
                           ("https://lite.duckduckgo.com/lite/", parse_ddg_lite)):  # fmt: skip
            try:
                f = await self.fetch(f"{url}?q={quote_plus(query)}", archive=False, browser=False)
            except WireFetchError as e:
                blocked = e
                continue
            if hits := parse(f.text):
                return hits
            if f.status == 202 or "anomaly-modal" in f.text:  # its bot check answers 202
                blocked = WireFetchError(f"asked for a bot check (HTTP {f.status})")
        if blocked:
            raise blocked
        return []

    async def _brave(self, query: str) -> list[WireSearchHit]:
        html = await self._html(f"https://search.brave.com/search?q={quote_plus(query)}&source=web")
        hits = parse_brave(html)
        if not hits and 'href="/go/v1/' in html:
            raise WireFetchError("answered, but hides the addresses of its results")
        return hits

    async def _searxng(self, query: str) -> list[WireSearchHit]:
        base = os.environ["WIRE_SEARXNG_URL"].rstrip("/")
        # A self-hosted instance the user configured, often on localhost.
        data, _ = await self.fetch_json(f"{base}/search?q={quote_plus(query)}&format=json",
                                        allow_private=True)  # fmt: skip
        return [WireSearchHit(url=r["url"], title=r.get("title", ""), snippet=r.get("content", ""),
                              source="searxng") for r in data.get("results", [])]  # fmt: skip

    async def _exa(self, query: str) -> list[WireSearchHit]:
        f = await self.ctx.pool.get(
            "https://api.exa.ai/search",
            method="POST",
            impersonate=None,
            headers={"x-api-key": os.environ["EXA_API_KEY"], "content-type": "application/json"},
            json_body={"query": query, "numResults": 10, "contents": {"highlights": True}},
        )
        data = parse_json(f.content)
        return [
            WireSearchHit(url=r["url"], title=r.get("title") or r["url"],
                          snippet=" ".join(r.get("highlights") or []), source="exa")
            for r in data.get("results", [])
        ]  # fmt: skip

    async def search(self, query, *, limit=5, sort="relevance"):
        engines = [self._ddg, self._brave]
        if os.environ.get("WIRE_SEARXNG_URL"):
            engines.append(self._searxng)
        if os.environ.get("EXA_API_KEY"):
            engines.append(self._exa)

        failed = []

        async def safe(engine):
            try:
                return await asyncio.wait_for(engine(query), ENGINE_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001 - one engine down must not sink the search
                why = "timed out" if isinstance(e, TimeoutError) else scrub(str(e))[:120]
                failed.append(f"{engine.__name__.strip('_')}: {why or type(e).__name__}")
                return []

        found = await asyncio.gather(*(safe(e) for e in engines))
        if failed and not any(found):  # blocked is not the same as nothing found
            which = "every search engine failed" if len(failed) == len(engines) else (
                "no results, and not every search engine answered")  # fmt: skip
            raise WireFetchError(
                f"{which} ({'; '.join(failed)}). Set WIRE_SEARXNG_URL to a SearXNG instance or "
                "EXA_API_KEY to add one that does not block this address"
            )
        return fuse(found, limit)


CHANNEL = SearchChannel
