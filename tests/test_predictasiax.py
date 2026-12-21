# Engineered by uncoalesced
"""Offline fixture test for the opt-in PredictAsiaX channel."""

from agent_wire import __version__
from agent_wire.channels.tier2_pro import predictasiax
from agent_wire.research.planner import make_plan, normalize_sources
from agent_wire.router import ALL_PLATFORMS, route_platform, route_url

THIN_MARKET = {
    "id": "m_btc_150k_2026",
    "template_id": "tpl_asset_above_by",
    "title": "Will BTC close above $150,000 in 2026?",
    "category": "crypto",
    "question": "Will BTC close above $150,000 on 2026-12-31?",
    "prices": {"yes": 0.62, "no": 0.38},
    "volume_usd": "12.50",
    "open_interest_usd": "0",
    "status": "trading",
    "opens_at_ms": 1796000000000,
    "closes_at_ms": 1798761600000,
    "created_at_ms": 1796000000000,
    "market_fee": 0.02,
}

LIQUID_MARKET = {
    **THIN_MARKET,
    "id": "m_eth_10k_2026",
    "title": "Will ETH close above $10,000 in 2026?",
    "prices": {"yes": 0.25, "no": 0.75},
    "volume_usd": "2500.00",
    "open_interest_usd": "1200.00",
}

MARKETS_RESPONSE = {
    "ok": True,
    "api_version": "v1",
    "data": {
        "markets": [THIN_MARKET, LIQUID_MARKET],
        "page": {"next_cursor": None, "limit": 10},
    },
    "meta": {"request_id": "req_1"},
}

RESOLUTION_NO_SOURCE = {
    "ok": True,
    "api_version": "v1",
    "data": {
        "status": "trading",
        "settled_at_ms": None,
    },
}


def test_predictasiax_parsing_attribution_low_liquidity_and_opt_in(make_ctx, run):
    # Routing and opt-in isolation
    assert route_url("https://predictasiax.com/market/m_btc_150k_2026") == "predictasiax"
    assert route_platform("predictasiax") == "predictasiax"
    assert route_platform("pax") == "predictasiax"
    assert "predictasiax" not in ALL_PLATFORMS
    assert "predictasiax" not in make_plan("bitcoin").sources
    assert "predictasiax" not in make_plan("", mode="discover").sources
    assert "predictasiax" not in normalize_sources("all")
    assert normalize_sources(["predictasiax"]) == ["predictasiax"]
    assert normalize_sources(["pax"]) == ["predictasiax"]

    # Search, feed, and read with offline fixtures
    ctx = make_ctx(
        {
            "/v1/markets/m_btc_150k_2026/resolution": RESOLUTION_NO_SOURCE,
            "/v1/markets": MARKETS_RESPONSE,
        }
    )
    ch = ctx.channel("predictasiax")

    hits = run(ch.search("btc", limit=5))
    assert len(hits) == 2

    thin, liquid = hits
    assert thin.url == "https://predictasiax.com/market/m_btc_150k_2026"
    assert "Yes 62% · No 38%" in thin.snippet
    assert "Vol $12.50 · OI $0" in thin.snippet
    assert "[LOW LIQUIDITY]" in thin.snippet
    assert "Closes 2027-01-01 00:00 UTC" in thin.snippet
    assert predictasiax.ATTRIBUTION in thin.snippet

    assert "[LOW LIQUIDITY]" not in liquid.snippet
    assert "Vol $2,500 · OI $1,200" in liquid.snippet
    assert predictasiax.ATTRIBUTION in liquid.snippet

    feed_doc = run(ch.feed("trending", limit=5))
    assert "PredictAsiaX" in feed_doc.title
    assert predictasiax.ATTRIBUTION in feed_doc.body
    assert "https://predictasiax.com/market/m_btc_150k_2026" in feed_doc.body

    read_doc = run(ch.read("https://predictasiax.com/market/m_btc_150k_2026"))
    assert read_doc.title == THIN_MARKET["title"]
    assert "Venue: PredictAsiaX" in read_doc.body
    assert predictasiax.ATTRIBUTION in read_doc.body
    assert "[LOW LIQUIDITY]" in read_doc.body
    assert "Resolution source: resolution source not stated" in read_doc.body
    assert read_doc.metadata["low_liquidity"] is True

    # Verify User-Agent and anonymous=True on every request
    assert ctx.waterfall.calls
    for _, kw in ctx.waterfall.calls:
        assert kw.get("anonymous") is True
        assert kw.get("headers", {}).get("User-Agent") == f"agent-wire/{__version__}"
