# Engineered by uncoalesced
"""PredictAsiaX prediction markets (public REST API, opt-in, anonymous read-only)."""

import asyncio
import math
from urllib.parse import parse_qs, quote, urlsplit

from agent_wire import __version__
from agent_wire.auth.rate_limiter import RateLimiter
from agent_wire.channels.base import Channel, WireUnsupported, listing, ts
from agent_wire.engine.errors import WireFetchError
from agent_wire.models import WireSearchHit

API = "https://api.predictasiax.com/v1"
SITE = "https://predictasiax.com"
MARKET_URL = "https://predictasiax.com/market/"
VENUE = "PredictAsiaX"
ATTRIBUTION = "Prices via PredictAsiaX — predictasiax.com"
LOW_LIQUIDITY_USD = 1000.0
USER_AGENT = f"agent-wire/{__version__}"
# Public API limit is 600 requests per 60 seconds (10 req/s); pace conservatively below that.
_LIMITER = RateLimiter(interval=0.11, jitter=(0.0, 0.02))


def _usd(value) -> float:
    try:
        amount = float(value)
    except (ValueError, TypeError):
        return 0.0
    return amount if math.isfinite(amount) else 0.0


def _fmt_usd(amount: float) -> str:
    if amount % 1:
        return f"${amount:,.2f}"
    return f"${int(amount):,}"


def _fmt_prices(prices: dict | None) -> str:
    p = prices if isinstance(prices, dict) else {}
    parts = []
    for key, label in (("yes", "Yes"), ("no", "No")):
        raw = p.get(key)
        try:
            parts.append(
                f"{label} {round(float(raw) * 100)}%" if raw is not None else f"{label} n/a"
            )
        except (ValueError, TypeError, OverflowError):
            parts.append(f"{label} n/a")
    return " · ".join(parts)


def _fmt_close(closes_at_ms) -> str:
    dt = ts(closes_at_ms)
    return f"Closes {dt.strftime('%Y-%m-%d %H:%M UTC')}" if dt else "Closes unknown"


def market_url(market: dict) -> str:
    mid = str(market.get("id") or "").strip()
    return f"{MARKET_URL}{quote(mid)}" if mid else SITE


def is_low_liquidity(market: dict) -> bool:
    return (
        _usd(market.get("volume_usd")) < LOW_LIQUIDITY_USD
        or _usd(market.get("open_interest_usd")) < LOW_LIQUIDITY_USD
    )


def market_summary(market: dict) -> str:
    vol = _usd(market.get("volume_usd"))
    oi = _usd(market.get("open_interest_usd"))
    bits = [
        _fmt_prices(market.get("prices")),
        f"Vol {_fmt_usd(vol)}",
        f"OI {_fmt_usd(oi)}",
    ]
    if is_low_liquidity(market):
        bits.append("[LOW LIQUIDITY]")
    bits.append(_fmt_close(market.get("closes_at_ms")))
    bits.append(ATTRIBUTION)
    return " · ".join(bits)


def market_hit(market: dict) -> WireSearchHit:
    vol = _usd(market.get("volume_usd"))
    oi = _usd(market.get("open_interest_usd"))
    return WireSearchHit(
        url=market_url(market),
        title=market.get("title") or market.get("question") or "",
        snippet=market_summary(market),
        source="predictasiax",
        rank_score=vol,  # undated: a market is live until it closes, however old it is
        engagement={"volume": int(vol), "open_interest": int(oi)},
    )


def _markets_from(payload) -> list[dict]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("markets"), list):
        raise WireFetchError("predictasiax: the API answered in an unknown form")
    return [m for m in data["markets"] if isinstance(m, dict)]


def _resolution_data(payload) -> dict:
    data = payload.get("data", payload) if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


def _resolution_source(market: dict, res: dict, fetched: bool) -> str:
    for obj in (res, market):
        for key in ("resolution_source", "primary_source_url", "oracle_source", "source_name"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "resolution source not stated" if fetched else "could not be fetched"


def _feed_item(market: dict) -> dict:
    return {
        "title": market.get("title") or market.get("question") or market.get("id") or "",
        "url": market_url(market),
        "meta": [VENUE],
        "snippet": market_summary(market),
    }


class PredictAsiaXChannel(Channel):
    name = "predictasiax"

    async def _api(self, path: str):
        await _LIMITER.wait("api.predictasiax.com")
        return await self.fetch_json(
            f"{API}{path}",
            headers={"User-Agent": USER_AGENT},
            anonymous=True,
        )

    async def search(self, query, *, limit=5, sort="relevance", since=None):
        data, _ = await self._api(f"/markets?q={quote(query)}&limit={max(limit, 5)}")
        markets = _markets_from(data)
        if since:
            markets = [m for m in markets if (t := ts(m.get("closes_at_ms"))) is None or t >= since]
        return [market_hit(m) for m in markets[:limit]]

    async def feed(self, target="trending", *, sort="hot", limit=10):
        clean = target.strip()
        if clean.lower() not in ("trending", "hot", "top", "all", ""):
            data, f = await self._api(f"/markets?q={quote(clean)}&limit={limit}")
            url = f"{SITE}/all-markets?q={quote(clean)}"
            title = f"{VENUE} · {clean}"
        else:
            data, f = await self._api(f"/markets?limit={limit}")
            url = SITE
            title = f"{VENUE} · markets"
        items = [_feed_item(m) for m in _markets_from(data)[:limit]]
        body = f"{ATTRIBUTION}\n\n{listing(items)}" if items else ATTRIBUTION
        return self.doc(f, url, title=title, body=body)

    async def trending_hits(self, limit=10) -> list[WireSearchHit]:
        data, _ = await self._api(f"/markets?limit={limit}")
        return [market_hit(m) for m in _markets_from(data)[:limit]]

    async def read(self, url, *, query=None, section=None, include_comments=True):
        parts = [p for p in urlsplit(url).path.split("/") if p]
        if not parts or parts == ["all-markets"]:
            q = parse_qs(urlsplit(url).query).get("q", ["trending"])[0]
            return await self.feed(q)
        if len(parts) >= 3 and parts[0] == "v1" and parts[1] == "markets":
            market_id = parts[2]
        elif len(parts) >= 2 and parts[0] in ("market", "markets"):
            market_id = parts[1]
        else:
            raise WireUnsupported("predictasiax: only /market/<id> URLs and the front page")

        (data, f), resolution = await asyncio.gather(
            self._api(f"/markets?q={quote(market_id)}&limit=10"),
            self.optional(self._api(f"/markets/{quote(market_id)}/resolution")),
        )
        markets = _markets_from(data)
        market = next((m for m in markets if str(m.get("id") or "") == market_id), None)
        if market is None:
            raise WireUnsupported(f"predictasiax: no market {market_id!r}")

        res_data = _resolution_data(resolution[0]) if resolution else {}
        res_status = res_data.get("status") or market.get("status") or "unknown"
        settled = ts(
            res_data.get("settled_at_ms")
            or res_data.get("settlement_time_ms")
            or res_data.get("settled_at")
        )
        res_source = _resolution_source(market, res_data, resolution is not None)

        vol = _usd(market.get("volume_usd"))
        oi = _usd(market.get("open_interest_usd"))
        low_liq = is_low_liquidity(market)
        title = market.get("title") or market.get("question") or market_id
        question = market.get("question") or ""
        link = market_url(market)

        lines = [
            f"Venue: {VENUE}",
            ATTRIBUTION,
            "",
        ]
        if question and question != title:
            lines.append(f"Question: {question}")
        lines.append(f"Prices: {_fmt_prices(market.get('prices'))}")
        liq_flag = " [LOW LIQUIDITY]" if low_liq else ""
        lines.append(f"Volume: {_fmt_usd(vol)} · Open Interest: {_fmt_usd(oi)}{liq_flag}")
        lines.append(
            f"Status: {market.get('status') or 'unknown'} · {_fmt_close(market.get('closes_at_ms'))}"
        )
        res_bits = [f"Resolution status: {res_status}"]
        if settled:
            res_bits.append(f"Settlement: {settled.strftime('%Y-%m-%d %H:%M UTC')}")
        res_bits.append(f"Resolution source: {res_source}")
        lines.append(" · ".join(res_bits))
        lines.append(f"Link: {link}")

        return self.doc(
            f,
            link,
            title=title,
            timestamp=ts(market.get("created_at_ms")),
            body="\n".join(lines),
            metadata={
                "venue": VENUE,
                "volume_usd": vol,
                "open_interest_usd": oi,
                "low_liquidity": low_liq,
                "status": str(market.get("status") or "unknown"),
                "resolution_source": res_source,
            },
        )


CHANNEL = PredictAsiaXChannel
