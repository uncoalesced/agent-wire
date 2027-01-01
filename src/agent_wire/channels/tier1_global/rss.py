"""RSS 2.0 / Atom / JSON Feed reader (defusedxml: no DTDs, entities or external references)."""

import asyncio

import defusedxml.ElementTree as ET  # untrusted feeds: no entity expansion, no DTDs

from agent_wire.channels.base import Channel, WireUnsupported, html_text, listing, ts
from agent_wire.engine.http_pool import Fetched
from agent_wire.firewall.outbound_privacy import loads
from agent_wire.models import WireDocument

MAX_ITEMS = 50


class NotAFeed(WireUnsupported):
    """The URL answered with something other than RSS / Atom / JSON Feed (often an HTML page)."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, *names):
    for c in el:
        if _local(c.tag) in names:
            return c
    return None


def _text(el, *names) -> str:
    """First non-empty child text, trying `names` in priority order (<media:content> is empty)."""
    for name in names:
        for c in el:
            if _local(c.tag) == name and (text := (c.text or "").strip()):
                return text
    return ""


def parse_feed(content: bytes) -> tuple[str, list[dict]]:
    if content.lstrip().startswith(b"{"):
        try:
            data = loads(content)
        except ValueError as e:
            raise NotAFeed("not a feed (bad JSON)") from e
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise NotAFeed("not a feed (JSON without items)")
        items = [
            {
                "title": it.get("title") or (it.get("content_text") or "")[:80],
                "url": it.get("url") or it.get("external_url") or it.get("id"),
                "date": ts(it.get("date_published")),
                "summary": it.get("summary") or it.get("content_text") or html_text(it.get("content_html") or ""),
            }
            for it in data["items"][:MAX_ITEMS]  # slice first: html_text is the slow part
            if isinstance(it, dict)
        ]  # fmt: skip
        return data.get("title") or "", items

    try:
        root = ET.fromstring(content)
    except (ET.ParseError, ValueError) as e:  # ValueError: defusedxml refused it
        raise NotAFeed(f"not a feed ({e})") from e
    if _local(root.tag).lower() not in ("rss", "rdf", "feed"):
        raise NotAFeed(f"not a feed (root element <{_local(root.tag)}>)")
    channel = _child(root, "channel")
    if channel is not None:  # RSS 2.0 / 0.9x
        entries, title = [e for e in channel if _local(e.tag) == "item"], _text(channel, "title")
        if not entries:  # RSS 1.0 puts items beside the channel
            entries = [e for e in root if _local(e.tag) == "item"]
    else:  # Atom
        entries, title = [e for e in root if _local(e.tag) == "entry"], _text(root, "title")

    items = []
    for e in entries[:MAX_ITEMS]:
        link = _text(e, "link")
        if not link:
            for c in e:
                if _local(c.tag) == "link" and c.get("rel", "alternate") == "alternate":
                    link = c.get("href", "")
                    break
        summary = _text(e, "description", "summary", "encoded", "content")
        items.append(
            {
                "title": _text(e, "title"),
                "url": link or _text(e, "guid", "id"),
                "date": ts(_text(e, "pubDate", "published", "updated", "date")),
                "summary": html_text(summary) if "<" in summary else summary,
            }
        )
    return title, items


def render_items(items: list[dict]) -> str:
    return listing(
        [
            {
                "title": it["title"],
                "url": it["url"],
                "meta": [it["date"].date().isoformat() if it["date"] else None],
                "snippet": it["summary"],
            }
            for it in items
        ]
    )


class RssChannel(Channel):
    name = "rss"

    def document(self, f: Fetched, url: str, limit: int = MAX_ITEMS) -> WireDocument:
        title, items = parse_feed(f.content)
        return self.doc(f, url, title=title or url, body=render_items(items[:limit]),
                        metadata={"items": len(items)})  # fmt: skip

    async def read(self, url, *, query=None, section=None, include_comments=True):
        f = await self.fetch(url, browser=False)
        try:
            return await asyncio.to_thread(self.document, f, url)
        except NotAFeed:  # a /feed-looking URL that serves a page: read it as one
            return await self.ctx.channel("web").read(url, query=query, section=section)

    async def feed(self, target, *, sort="hot", limit=10):
        f = await self.fetch(target, browser=False)
        return await asyncio.to_thread(self.document, f, target, limit)


CHANNEL = RssChannel
