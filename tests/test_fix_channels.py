"""Channels: an extra that fails must not cost the page, and each URL goes to the right reader."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeWaterfall, fetched
from curl_cffi.requests.exceptions import RequestException
from test_channels_tier2_3 import ctx_with

from agent_wire.channels.base import Context, WireUnsupported
from agent_wire.channels.tier1_global import reddit, rss, wikipedia, x_twitter
from agent_wire.channels.tier2_pro import fediverse, markets, meta_social, predictasiax, publishing
from agent_wire.channels.tier2_pro.news import matches
from agent_wire.engine.errors import WireFetchError
from agent_wire.models import WireSearchHit
from agent_wire.research.planner import make_plan
from agent_wire.research.scoring import Item, score_items
from agent_wire.router import route_platform

ARTICLE = (
    "<html><body><article><p>" + "An ordinary page of text. " * 20 + "</p></article></body></html>"
)
NOW = datetime.now(UTC)


class Pool:
    """Answers by first matching URL part; an exception instance is raised."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def get(self, url, **kw):
        self.calls.append(url)
        for part, r in self.routes.items():
            if part in url:
                r = r.pop(0) if isinstance(r, list) and r and not isinstance(r[0], dict) else r
                if isinstance(r, Exception):
                    raise r
                return r if hasattr(r, "status") else fetched(r, url=url)
        raise RequestException(f"no route {url}")


def pooled(routes, pages=None):
    return Context(pool=Pool(routes), waterfall=FakeWaterfall(pages or {}))


def read(run, channel, url, routes, **kw):
    return run(ctx_with(routes).channel(channel).read(url, **kw))


def down(url, kw):
    raise WireFetchError(f"{url}: HTTP 503")


# ---- the page survives a failed extra -----------------------------------------------------------


def test_devto_and_mastodon_keep_the_post(run):
    post = {"id": 7, "title": "T", "body_markdown": "the post body", "comments_count": 3}
    rts = {"/comments?a_id=7": down, "/articles/u/t": post}
    assert read(run, "devto", "https://dev.to/u/t", rts).body == "the post body"
    status = {"id": "9", "content": "<p>toot text</p>", "account": {"acct": "ann"}}
    rts = {"/statuses/9/context": down, "/statuses/9": status}
    assert read(run, "fediverse", "https://m.example/@ann/9", rts).body == "toot text"


def test_v2ex_and_stackoverflow_keep_the_question(run):
    rts = {
        "replies/show": down,
        "topics/show": [{"title": "t", "content": "topic body", "replies": 2}],
    }
    assert read(run, "v2ex", "https://www.v2ex.com/t/1", rts).body == "topic body"
    q = {"items": [{"title": "Q", "body": "<p>question body</p>"}]}
    rts = {"/questions/5/answers": down, "/questions/5?": q}
    assert (
        read(run, "stackoverflow", "https://stackoverflow.com/questions/5", rts).body
        == "question body"
    )


def test_short_medium_story_survives_a_dead_archive(run):
    short = "<html><body><article><p>A short story, told in one line of text.</p></article></body></html>"
    ctx = pooled({"archive.org": RequestException("down")}, {"medium.com": short})
    doc = run(ctx.channel("publishing").read("https://medium.com/@a/story-1"))
    assert "short story" in doc.body


def test_deleted_substack_comment_keeps_its_replies():
    raw = [{"id": 1, "body": None, "children": [{"id": 2, "body": "still here"}]},
           {"id": 3, "body": None, "children": []}]  # fmt: skip
    (parent,) = publishing.parse_substack_comments(raw)
    assert parent.body == "[deleted]" and parent.replies[0].body == "still here"


def test_bilibili_keeps_the_video_when_extras_fail(run):
    nav = {
        "data": {
            "wbi_img": {
                "img_url": f"https://x/{'a' * 32}.png",
                "sub_url": f"https://x/{'b' * 32}.png",
            }
        }
    }
    view = {"code": 0, "data": {"title": "video", "desc": "about it", "aid": 5, "cid": 6}}
    ctx = pooled({"/nav": nav, "/wbi/view": view, "/player/": RequestException("reset"),
                  "/reply/": RequestException("reset"), "www.bilibili.com": "home"})  # fmt: skip
    doc = run(ctx.channel("bilibili").read("https://www.bilibili.com/video/BV1xx411c7mD"))
    assert doc.title == "video" and "about it" in doc.body and "login" not in doc.body


def test_xueqiu_keeps_the_quote_and_reprimes(run):
    quote = {"data": {"quote": {"name": "N", "symbol": "SH1", "current": 5}}}
    pool_routes = {"status.json": RequestException("reset"), "stock.xueqiu.com": [fetched(quote)] * 1
                   + [fetched("", status=400), fetched(quote)], "xueqiu.com/": "home"}  # fmt: skip
    ch = pooled(pool_routes).channel("xueqiu")
    assert "Price: 5" in run(ch.read("https://xueqiu.com/S/SH1")).body
    homes = lambda: sum(u == "https://xueqiu.com/" for u in ch.ctx.pool.calls)
    before = homes()
    assert "Price: 5" in run(ch.read("https://xueqiu.com/S/SH1", include_comments=False)).body
    assert homes() == before + 1  # the visitor cookie had expired: one new visit, one retry


def test_podcast_notes_survive_failed_transcription(run, monkeypatch):
    ep = {
        "props": {
            "pageProps": {
                "episode": {
                    "title": "E",
                    "shownotes": "the notes",
                    "enclosure": {"url": "https://a/x.mp3"},
                }
            }
        }
    }
    page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(ep)}</script>'
    from agent_wire.media import audio_transcriber

    async def boom(pool, url):
        raise RequestException("connection reset")

    monkeypatch.setattr(audio_transcriber, "enabled", lambda: True)
    monkeypatch.setattr(audio_transcriber, "transcribe", boom)
    doc = read(run, "xiaoyuzhou", "https://www.xiaoyuzhoufm.com/episode/1", {"episode/1": page})
    assert doc.body.startswith("the notes") and "connection reset" in doc.body
    with pytest.raises(WireUnsupported):
        read(run, "xiaoyuzhou", "https://www.xiaoyuzhoufm.com/podcast/1", {"podcast/1": ARTICLE})


def test_github_search_keeps_repos_when_issues_fail(run):
    repo = {"html_url": "https://github.com/a/b", "full_name": "a/b"}
    ctx = ctx_with({"/search/issues": down, "/search/repositories": {"items": [repo]}})
    assert len(run(ctx.channel("github").search("x", since=NOW))) == 1


def test_youtube_says_when_captions_failed(run):
    player = {"videoDetails": {"title": "t", "shortDescription": "d"}, "captions": {
        "playerCaptionsTracklistRenderer": {"captionTracks": [{"baseUrl": "https://yt/cap?a=1", "languageCode": "en"}]}}}  # fmt: skip
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    doc = read(run, "youtube", url, {"/player": player, "yt/cap": down})
    assert "could not be fetched" in doc.body
    doc = read(run, "youtube", url, {"/player": {"videoDetails": {"title": "t"}}})
    assert "No captions available" in doc.body


# ---- independent requests go out together --------------------------------------------------------


def test_extras_are_fetched_at_the_same_time(run):
    """Each request waits until the other has started, so a serial reader would hang."""

    def pair(first, second, a, b):
        started = {first: asyncio.Event(), second: asyncio.Event()}

        class Together(FakeWaterfall):
            async def fetch(self, url, **kw):
                mine, other = (second, first) if second in url else (first, second)
                started[mine].set()
                await asyncio.wait_for(started[other].wait(), 2)
                return fetched(b if mine == second else a, url=url)

        return Context(pool=None, waterfall=Together({}))

    async def go():
        q = {"items": [{"title": "Q", "body": "b"}]}
        ctx = pair("/questions/5?", "/answers", q, {"items": [{"answer_id": 1, "body": "yes"}]})
        doc = await ctx.channel("stackoverflow").read("https://stackoverflow.com/questions/5")
        assert doc.comments[0].body == "yes"
        ctx = pair("/statuses/9", "/context", {"content": "x"}, {"descendants": []})
        await ctx.channel("fediverse").read("https://m.example/@ann/9")
        ctx = pair("/search/issues", "/repos?", {"items": []}, [])
        await ctx.channel("github").person("ann")

    run(go())


# ---- each URL goes to the right reader -----------------------------------------------------------


@pytest.mark.parametrize(
    "channel, url",
    [("markets", "https://finance.yahoo.com/news/some-article.html"),
     ("markets", "https://www.screener.in/screens/123/"),
     ("markets", "https://www.coingecko.com/en/categories"),
     ("stocktwits", "https://stocktwits.com/ann/message/123"),
     ("reddit", "https://i.redd.it/a.jpg"),
     ("reddit", "https://www.reddit.com/r/rust/wiki/index")],
)  # fmt: skip
def test_other_pages_are_read_as_pages(run, channel, url):
    assert read(run, channel, url, {url.split("/")[2]: ARTICLE}).channel == "web"


def test_symbols_are_decoded_once(run):
    assert markets._after("quote", ["quote", "%5EGSPC"]) == "^GSPC"
    ctx = ctx_with({"/streams/symbol/NVDA": {"symbol": {"watchlist_count": None}, "messages": []}})
    assert (
        "NVDA"
        in run(ctx.channel("stocktwits").read("https://www.stocktwits.com/symbol/NVDA")).title
    )


def test_nse_answer_without_a_price_is_an_error():
    with pytest.raises(ValueError):
        markets.nse_row({"info": {"symbol": "X"}, "priceInfo": None})


@pytest.mark.parametrize(
    "path, api",
    [("/r/rust/top", "/r/rust/top.json"), ("/r/rust", "/r/rust/hot.json"),
     ("/r/comments", "/r/comments/hot.json"), ("/user/ann", "/user/ann/submitted.json"),
     ("/user/ann/submitted", "/user/ann/submitted.json"),
     ("/user/ann/comments", "/user/ann/comments.json"),
     ("/r/rust/comments", None), ("/r/rust/comments/abc123/title", "/comments/abc123/title.json")],
)  # fmt: skip
def test_reddit_paths(run, path, api):
    post = {"kind": "t3", "data": {"title": "T", "permalink": "/r/rust/comments/abc123/"}}
    listing = {"data": {"children": [post]}}
    data = [listing, {"data": {"children": []}}] if "abc123" in path else listing
    ctx = ctx_with({".json": data, "reddit.com": ARTICLE})
    doc = run(ctx.channel("reddit").read(f"https://www.reddit.com{path}"))
    asked = [u for u, _ in ctx.waterfall.calls]
    assert any(api in u for u in asked) if api else doc.channel == "web"


def test_reddit_empty_thread_falls_back_and_comments_can_be_left_out(run):
    post = {"title": "archived", "selftext": "body", "is_self": True}
    reply = {"kind": "t1", "data": {"id": "1", "body": "hi"}}
    rts = {"www.reddit.com": [{"data": {"children": []}}], "/posts/ids": {"data": [post]},
           "/comments/tree": {"data": [reply]}}  # fmt: skip
    url = "https://www.reddit.com/r/a/comments/abc123/x"
    assert read(run, "reddit", url, rts).comments[0].body == "hi"
    assert read(run, "reddit", url, rts, include_comments=False).comments == []


def test_reddit_token_failure_is_remembered_and_not_fatal(run, monkeypatch):
    monkeypatch.setenv("REDDIT_CLIENT_ID", "id")
    ctx = pooled({"access_token": RequestException("reset")},
                 {"www.reddit.com": {"data": {"children": []}}})  # fmt: skip
    for _ in range(3):
        run(ctx.channel("reddit").feed("r/rust"))
    assert len(ctx.pool.calls) == 1


def test_reddit_rss_link_is_decoded():
    atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>t3_1</id><title>T</title><content>'
            '&lt;a href="https://a.example/?x=1&amp;amp;u=reddit.com"&gt;[link]&lt;/a&gt;'
            "</content></entry></feed>")  # fmt: skip
    (hit,) = reddit.rss_hits(atom.encode())
    assert hit.link == "https://a.example/?x=1&u=reddit.com"


# ---- X -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["search?q=rust", "home", "hashtag/foo", "i/lists/1", "Explore"])
def test_x_site_pages_are_not_people(run, path):
    with pytest.raises(WireUnsupported, match="wire_search"):
        read(run, "x", f"https://x.com/{path}", {})


def x_session(answers):
    class Vault:
        def get(self, domain):
            return {"auth_token": "a", "ct0": "b"}

        async def cookies_for(self, domain):
            return self.get(domain)

    ctx = pooled(answers, {"syndication": "<html></html>"})
    ctx.vault = Vault()
    ch = ctx.channel("x")
    ch._query_ids = {op: "q" for op in ("UserByScreenName", "UserTweets", "SearchTimeline")}
    return ch


def test_x_errors_are_errors(run):
    bad = {"errors": [{"message": "Something broke"}], "data": None}
    with pytest.raises(WireFetchError, match="Something broke"):
        run(x_session({"SearchTimeline": bad}).search("rust"))
    with pytest.raises(WireFetchError):
        run(x_session({"SearchTimeline": "<html>busy</html>"}).search("rust"))
    with pytest.raises(WireUnsupported, match="no account"):
        run(x_session({"UserByScreenName": {"data": {"user": None, "x": 1}}}).feed("@nobody"))
    with pytest.raises(WireFetchError, match="401"):
        ch = x_session({"notifications": fetched({}, status=401)})
        ch.ctx.vault.cookies_for = lambda d: asyncio.sleep(
            0, {"auth_token": "a", "ct0": "b", "twid": "u=1"}
        )
        run(ch.me("notifications"))


def test_x_timeline_from_a_session_is_labelled(run):
    user = {"data": {"user": {"result": {"rest_id": "1"}}}}
    doc = run(x_session({"UserByScreenName": user, "UserTweets": user}).feed("@ann"))
    assert doc.auth == "cookie"


@pytest.mark.parametrize("state", ['{"props":{"pageProps":{"timeline":null}}}', "{broken", "[]"])
def test_x_odd_timeline_is_empty(state):
    html = f'<script id="__NEXT_DATA__">{state}</script>'
    assert x_twitter.parse_syndication_timeline(html) == []


# ---- odd answers ---------------------------------------------------------------------------------


def test_old_open_markets_stay_in_research():
    old = int((NOW - timedelta(days=45)).timestamp() * 1000)
    hit = predictasiax.market_hit({"id": "m", "title": "Will rust win", "created_at_ms": old})
    plan = make_plan("rust win", days=30)
    item = Item(hit=hit, query="rust win", origin="predictasiax")
    assert score_items([item], "rust win", plan.since, plan.until, 30)


def test_predictasiax_odd_numbers_and_payloads(run):
    market = {"id": "m", "volume_usd": "Infinity", "open_interest_usd": "nan",
              "prices": {"yes": "inf", "no": None}}  # fmt: skip
    assert "Vol $0" in predictasiax.market_summary(market)
    with pytest.raises(WireFetchError):
        run(ctx_with({"/markets": {"error": "busy"}}).channel("predictasiax").search("x"))
    ok = {"data": {"markets": [{"id": "m"}]}}
    ctx = ctx_with({"/resolution": down, "/markets": ok})
    doc = run(ctx.channel("predictasiax").read("https://predictasiax.com/market/m"))
    assert "Resolution source: could not be fetched" in doc.body
    run(ctx.channel("predictasiax").read("https://predictasiax.com/all-markets?q=rust%20lang"))
    assert "q=rust%20lang" in ctx.waterfall.calls[-1][0]


def test_missing_things_are_errors(run):
    empty = '<feed xmlns="http://www.w3.org/2005/Atom"></feed>'
    with pytest.raises(WireUnsupported, match="no paper"):
        read(run, "arxiv", "https://arxiv.org/abs/2401.99999", {"export.arxiv.org": empty})
    with pytest.raises(ValueError):
        meta_social.parse_ig_profile({"data": {"user": None}})
    for url in ("https://en.wikipedia.org/w/index.php?title=", "https://en.wikipedia.org/wiki/"):
        with pytest.raises(WireUnsupported):
            wikipedia.parse_wiki_url(url)
    for body in (b'{"items": null}', b'{"error": "x"}'):
        with pytest.raises(rss.NotAFeed):
            rss.parse_feed(body)
    assert rss.parse_feed(b'{"items": ["a", {"title": "b"}]}')[1][0]["title"] == "b"


def test_hub_search_tells_down_from_empty(run):
    nothing = {"pypi.org": "<html></html>", "registry.npmjs": {"objects": []},
               "crates.io": {"crates": []}, "huggingface": []}  # fmt: skip
    assert run(ctx_with(nothing).channel("hubs").search("zzz")) == []
    with pytest.raises(WireFetchError, match="npm"):
        run(ctx_with(nothing | {"registry.npmjs": down}).channel("hubs").search("zzz"))


def test_mastodon_hosts_and_endless_threads(run):
    for who in ("@a@evil.example/x?y=", "@a@b.example#c", "@a@localhost"):
        with pytest.raises(WireUnsupported):
            run(ctx_with().channel("fediverse").feed(who))
    chain = [{"id": str(i), "in_reply_to_id": str(i - 1), "content": "x"} for i in range(1, 5000)]
    (top,) = fediverse.parse_mastodon_context(chain, "0", "op")
    depth = 0
    while top.replies:
        (top,), depth = top.replies, depth + 1
    assert depth == fediverse.MAX_DEPTH


def test_lookalike_hosts_get_no_special_reader(run):
    doc = read(run, "fediverse", "https://evilbsky.app/profile/a", {"evilbsky.app": ARTICLE})
    assert doc.channel == "web"


def test_news_matches_words_and_sorts_by_date(run):
    hit = lambda t: WireSearchHit(url="u", title=t, source="s")
    assert not matches(hit("Maintainer said no"), "ai") and matches(
        hit("New AI agents"), "ai agent"
    )
    item = "<item><title>{}</title><link>https://{}.example/</link><pubDate>{}</pubDate></item>"
    stamp = lambda h: (NOW - timedelta(hours=h)).strftime("%a, %d %b %Y %H:%M:%S GMT")
    feed = lambda *i: f"<rss><channel>{''.join(i)}</channel></rss>"
    tm = feed(*(item.format("rust news", f"tm{n}", stamp(5 + n)) for n in range(9)))
    gn = feed(*(item.format("rust story", f"gn{n}", stamp(n)) for n in range(3)))
    ch = ctx_with({"techmeme": tm, "news.google": gn}).channel("news")
    hits = run(ch.search("rust", limit=6))
    assert {h.source for h in hits} == {"news", "techmeme"}
    dates = [h.timestamp for h in run(ch.search("rust", limit=6, sort="new"))]
    assert dates == sorted(dates, reverse=True)
    down_tm = ctx_with({"techmeme": down, "news.google": gn}).channel("news")
    assert len(run(down_tm.search("rust"))) == 3


def test_lobsters_is_not_hacker_news():
    with pytest.raises(ValueError, match="unknown platform"):
        route_platform("lobsters")


def test_short_link_is_followed_to_the_note(run):
    note = "https://www.xiaohongshu.com/explore/" + "a" * 24
    state = {"note": {"noteDetailMap": {"a" * 24: {"note": {"title": "N", "desc": "the note"}}}}}
    page = f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"
    ctx = ctx_with({"xhslink.com": fetched("<html></html>", url=note), "explore/": page})
    doc = run(ctx.channel("xiaohongshu").read("http://xhslink.com/abc"))
    assert doc.body == "the note"
