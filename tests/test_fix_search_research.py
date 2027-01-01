"""Web search that says when it was blocked, quotes that match word for word, research fixes."""

import json
import random
import time
from datetime import UTC, datetime, timedelta

import pytest
from conftest import fetched
from test_citations import FakePool, check, gone, make_wire, no_host, page, run
from test_research import hit, routes

from agent_wire.channels.tier1_global.search import url_key
from agent_wire.engine.errors import WireFetchError
from agent_wire.firewall.outbound_privacy import WirePrivacyBlockError
from agent_wire.research import brief, briefing, watch
from agent_wire.research.cluster import _jaccard, _title_words, cluster
from agent_wire.research.engine import Researcher
from agent_wire.research.planner import has_term, make_plan, terms
from agent_wire.research.scoring import Item, relevance
from agent_wire.verify import citations
from agent_wire.verify.citations import extract_citations, find_urls, quote_found

# ---- web search ----------------------------------------------------------------------------------

CHALLENGE = (
    "<html><body><div class='anomaly-modal'>Select all squares with a duck</div></body></html>"
)
DDG_HIT = "<div class='result'><a class='result__a' href='https://a.example/x'>A title</a></div>"
EMPTY = "<html><body><div class='no-results'>No results.</div></body></html>"


def search(tmp_path, rts):
    w = make_wire(tmp_path, rts)
    try:
        return run(w.ctx.channel("search").search("anything at all"))
    finally:
        run(w.close())


@pytest.fixture(autouse=True)
def no_keys(monkeypatch):
    monkeypatch.delenv("EXA_API_KEY", raising=False)
    monkeypatch.delenv("WIRE_SEARXNG_URL", raising=False)


def test_blocked_search_is_not_an_empty_search(tmp_path):
    rts = {"duckduckgo.com": page(CHALLENGE, status=202), "search.brave.com": gone(429)}
    with pytest.raises(WireFetchError) as e:
        search(tmp_path, rts)
    for part in ("ddg", "bot check", "brave", "429", "WIRE_SEARXNG_URL", "EXA_API_KEY"):
        assert part in str(e.value)
    w = make_wire(tmp_path, rts)
    out = run(w.search("anything", "web"))
    assert "every search engine failed" in out and "no results" not in out
    run(w.close())


def test_no_hits_and_one_engine_down_are_ordinary(tmp_path):
    assert search(tmp_path, {"duckduckgo.com": page(EMPTY), "brave.com": page(EMPTY)}) == []
    hits = search(tmp_path, {"duckduckgo.com": page(DDG_HIT), "brave.com": gone(429)})
    assert [h.url for h in hits] == ["https://a.example/x"]
    lite = "<a class='result-link' href='https://b.example/y'>B</a>"
    rts = {"html.duckduckgo": gone(403), "lite.duckduckgo": page(lite), "brave.com": gone(429)}
    assert [h.url for h in search(tmp_path, rts)] == ["https://b.example/y"]
    with pytest.raises(WireFetchError, match="not every search engine answered.*ddg"):
        search(tmp_path, {"duckduckgo.com": gone(403), "brave.com": page(EMPTY)})


def test_brave_hidden_links_are_reported_not_mismatched(tmp_path):
    hidden = (
        "<div class='snippet' data-type='web'><a href=\"/go/v1/abc\"><div class='title'>Uv</div></a>"
        "<a href='https://docs.example/sub'>Sub page</a></div>"
    )
    with pytest.raises(WireFetchError, match="brave: answered, but hides"):
        search(tmp_path, {"duckduckgo.com": gone(403), "brave.com": page(hidden)})


def test_malformed_hit_url_does_not_raise():
    assert url_key("http://[abc") == "http://[abc"
    assert len(cluster([Item(hit=hit("one", "http://[abc")), Item(hit=hit("two", "u"))])) == 2


# ---- quotes --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "quote, body",
    [("the company reported that revenue rose sharply this year",
      "the company reported that revenue fell sharply this year"),
     ("it is without any doubt safe for young children",
      "it is without any doubt unsafe for young children"),
     ("वह दिन में यहाँ आया", "वह दान में यहाँ आया"),
     ("temperature fell to 5 degrees", "temperature fell to -5 degrees"),
     ("temperature fell to 5 degrees", "temperature fell to −5 degrees"),
     ("fee is 5 dollars", "fee is 5% dollars"),
     ("it is written in Python 3 only", "it is written in Python 3.12 only"),
     ("the tool is written in C today", "the tool is written in C++ today"),
     ("the price is $5 a month", "the price is €5 a month"),
     ("人工智能将改变世界经济", "人工智能将改变世界文化"),
     ("they are hard ... we choose to go", "we choose to go because they are hard")],
)  # fmt: skip
def test_altered_quotes_are_missing(quote, body):
    assert not quote_found(quote, body)


@pytest.mark.parametrize(
    "quote, body",
    [("reached 1000 million", "sales reached 1,000 million last year"),
     ("We choose to go ... because they are hard",
      "We choose to go to the moon, not because they are easy, but because they are hard."),
     ("We choose […] because they are easy", "We choose to go not because they are easy"),
     ("人工智能将改变世界", "专家认为，人工智能将改变世界经济。"),
     ("วันนี้อากาศดี", "เขาบอกว่าวันนี้อากาศดีมาก"),
     ("it isn’t over yet, he said", "“It isn't over yet,” he said"),
     ("the results were very clear", "the **results** were [very](https://a.example/b) clear[12]"),
     ("fell to -5 degrees", "it fell to −5 degrees"),
     ("from 2019 to 2020 it grew", "From 2019 to 2020, it grew"),
     ("the unsafe_name variable is set", "the `unsafe_name` variable is set")],
)  # fmt: skip
def test_true_quotes_are_found(quote, body):
    assert quote_found(quote, body)


def test_quote_check_on_a_big_page_is_quick():
    rng = random.Random(1)
    quote = [f"word{i}" for i in range(100)]
    body = " ".join(" ".join(rng.sample(quote, 100)) for _ in range(1000))
    t0 = time.perf_counter()
    assert not quote_found(" ".join(quote), body)
    assert time.perf_counter() - t0 < 5  # was over a minute


def test_every_quote_on_a_link_is_checked():
    text = ('"alpha beta gamma delta epsilon" https://example.com/x\n'
            '"totally invented words never said here" https://example.com/x')  # fmt: skip
    (c,) = extract_citations(text)
    assert len(c.quotes) == 2
    html = "<html><body><article><p>alpha beta gamma delta epsilon</p></article></body></html>"
    checker = citations.Checker(make_routes({"example.com": page(html)}), None)
    done = run(checker.check(c))
    assert done.verdict == "QUOTE_MISSING"
    assert done.missing == ["totally invented words never said here"]
    assert 'not on page: "totally invented' in citations.render([done], [])[0]


def make_routes(rts):
    from conftest import FakeWaterfall

    return FakeWaterfall(rts)


def quotes_in(line):
    return [q for c in extract_citations(line) for q in c.quotes]


def test_quote_pairing():
    line = 'He said "no way" and the report on this says "yes" at https://a.example/x'
    assert quotes_in(line) == []
    nested = "“the model is “very” safe for all children” https://a.example/x"
    assert quotes_in(nested) == ["the model is “very” safe for all children"]
    assert quotes_in("「人工智能将改变世界经济」https://a.example/x") == ["人工智能将改变世界经济"]
    above = '"a quote that sits above its link"\nhttps://a.example/x'
    assert quotes_in(above) == [] and citations.unlinked_quotes(above) == 1


def test_unlinked_quote_is_reported(tmp_path):
    w = make_wire(tmp_path, {"example.com": page("<p>hello there, this is a page</p>")})
    out = run(w.cite('"a quote that sits above its link"\nhttps://example.com/x'))
    assert "1 quoted passages have no link on their line: not checked" in out
    run(w.close())


@pytest.mark.parametrize(
    "text, url",
    [("见 https://a.example/x。", "https://a.example/x"),
     ("（https://b.example/y）", "https://b.example/y"),
     ("https://d.example/p…", "https://d.example/p"),
     ("https://c.example/?a[0]=1", "https://c.example/?a[0]=1"),
     ("https://c.example/p[1].", "https://c.example/p"),
     ("[t](https://en.wikipedia.org/wiki/Rust_(language))",
      "https://en.wikipedia.org/wiki/Rust_(language)")],
)  # fmt: skip
def test_where_a_link_ends(text, url):
    assert find_urls(text) == [url]


def test_long_runs_of_brackets_are_quick():
    for text in ("[" * 200_000, "“" * 50_000, '"a' * 50_000, "https://a.b/" + "[" * 50_000):
        t0 = time.perf_counter()
        extract_citations(text)
        assert time.perf_counter() - t0 < 3


# ---- verdicts ------------------------------------------------------------------------------------


def verdict(rts, url="https://example.com/post", **kw):
    return check(rts, url, pool=FakePool(True), **kw)[0]


def raises(exc):
    def raise_(url, kw):
        raise exc

    return raise_


def test_live_pages_are_never_called_dead():
    assert verdict({"example.com": gone(200)}).verdict == "BLOCKED"  # script-only page
    for status in (400, 405, 406, 418, 451):
        assert verdict({"example.com": gone(status)}).verdict == "UNREACHABLE", status
    big = raises(WireFetchError("https://example.com/post: response larger than 20 MB (X)"))
    assert verdict({"example.com": big}).verdict == "UNREACHABLE"
    assert verdict({"example.com": raises(WirePrivacyBlockError("x"))}).verdict == "BLOCKED"
    assert verdict({"example.com": raises(RecursionError())}).verdict == "UNREACHABLE"
    assert verdict({"example.com": gone(404)}).verdict == "ARCHIVED"


def test_login_wall_served_with_200_is_blocked():
    form = (
        "<html><title>Sign in</title><body><form>Sign in to continue reading</form></body></html>"
    )
    wall = fetched(form, url="https://example.com/login?next=/post")
    c = verdict({"example.com": wall}, quote="a true quote behind the wall")
    assert c.verdict == "BLOCKED" and "login" in c.note and not c.missing


@pytest.mark.parametrize(
    "title, text, gone_",
    [("Pricing", "No, a free tier does not exist. Paid plans start at $5.", False),
     ("Why the Higgs boson was not found", "A short note on the search so far.", False),
     ("Oops", "Sorry, we couldn't find that page.", True),
     ("Site", "This page could not be found.", True),
     ("Сайт", "К сожалению, страница не найдена.", True),
     ("Product not found | Shop", "Try our other offers.", True),
     ("Not Found", "Sorry.", True)],
)  # fmt: skip
def test_soft_404(title, text, gone_):
    html = f"<html><head><title>{title}</title></head><body><article><p>{text}</p></article></body></html>"
    c = check({"example.com": page(html)}, "https://example.com/post", pool=FakePool(False))[0]
    assert (c.verdict == "SOFT_404") is gone_


def test_internal_names_are_not_sent_to_the_archive():
    pool = FakePool()
    for host in ("wiki", "git.corp", "nas.local", "app.internal"):
        c = check({host: no_host}, f"https://{host}/secret-plan", pool=pool)[0]
        assert c.verdict == "UNREACHABLE" and not pool.calls
    check({"gone.example": no_host}, "https://gone.example/x", pool=pool)
    assert pool.calls


def test_archive_refused_by_policy_keeps_the_verdict():
    class Refusing:
        async def get(self, url, **kw):
            raise WireFetchError("not on the allow list")

    c = check({"example.com": gone(404)}, "https://example.com/x", pool=Refusing())[0]
    assert c.verdict == "DEAD" and c.status == 404


# ---- research ------------------------------------------------------------------------------------


def test_relevance_matches_words():
    assert relevance(hit("Google says goodbye", "u"), "go") == 0
    assert relevance(hit("Email rain in Spain", "u"), "ai") == 0
    for title, topic in (("New AI agents", "ai"), ("Golang 2", "go"), ("#rustlang tips", "rust"),
                         ("LLMs compared", "llm"), ("GPT-5 and Llama3", "llama"),
                         ("Kubernetes-native", "kubernetes"), ("C vs Rust", "C"),
                         ("人工智能的未来", "人工智能"), ("why C++ lives", "c++")):  # fmt: skip
        assert relevance(hit(title, "u"), topic) >= 1, title
    assert terms("C") == ["c"] and terms("the C language") == ["language"]
    assert has_term("node.js", "a node.js app") and not has_term("node.js", "nodexjs")


def test_window_starts_at_midnight():
    p = make_plan("rust", days=30, as_of=datetime(2027, 1, 1, 15, 0, tzinfo=UTC))
    assert p.since == datetime(2026, 12, 2, tzinfo=UTC)


def slow_cluster(items):
    """What cluster() did before: numbers recomputed for every pair."""
    words = [_title_words(i.hit.title) for i in items]
    digits = lambda ws: {w for w in ws if any(c.isdigit() for c in w)}
    return {(a, b) for a in range(len(items)) for b in range(a)
            if len(words[a]) >= 4 and len(words[b]) >= 4 and digits(words[a]) == digits(words[b])
            and _jaccard(words[a], words[b]) >= 0.6}  # fmt: skip


def test_clustering_result_is_unchanged():
    rng = random.Random(7)
    vocab = [
        "rust",
        "python",
        "ships",
        "faster",
        "compiler",
        "3.12",
        "2027",
        "kernel",
        "gpu",
        "90k",
    ]
    items = [Item(hit=hit(" ".join(rng.sample(vocab, 5)), f"https://x.example/{i}")) for i in range(60)]  # fmt: skip
    group = {id(i): n for n, c in enumerate(cluster(items)) for i in c.items}
    pairs = slow_cluster(items)
    assert pairs and all(group[id(items[a])] == group[id(items[b])] for a, b in pairs)


def test_lobsters_is_fetched_once(tmp_path):
    rts = routes() | {"lobste.rs": page(json.dumps([]), ctype="application/json")}
    w = make_wire(tmp_path, rts)
    run(Researcher(w).run("rust vs go", sources=["lobsters"], depth="deep"))
    assert sum("lobste.rs" in u for u, _ in w.ctx.waterfall.calls) == 1
    run(w.close())


STAMP = int((datetime.now(UTC) - timedelta(hours=1)).timestamp())


def story(n):
    return {"objectID": str(n), "title": f"Wire agent web access part{n}", "points": 10,
            "created_at_i": STAMP}  # fmt: skip


class Hook:
    def __init__(self, status=200):
        self.status, self.sent = status, []

    async def close(self):
        pass

    async def get(self, url, **kw):
        assert kw["follow"] is False
        self.sent.append([i["title"] for i in kw["json_body"]["new"]])
        return fetched("ok", url=url, status=self.status)


def test_watch_compares_with_its_own_last_run(tmp_path):
    stories = [story(1)]
    w = make_wire(tmp_path, {"hn.algolia.com": lambda u, k: fetched({"hits": stories}, url=u)})
    w.store.add_watch("agent web access", sources="hackernews", webhook="http://127.0.0.1:9/h")
    w.pool = hook = Hook()
    run(watch.run_watches(w))
    stories.append(story(2))
    run(briefing.digest(w, trending=False, save=False))  # saves a run of the same topic
    out = run(watch.run_watches(w))
    assert "1 new since run #1" in out and "part2" in out
    assert hook.sent[-1] == ["Wire agent web access part2"]

    stories.append(story(3))
    hook.status = 500
    assert "failed: HTTP 500" in run(watch.run_watches(w))
    hook.status = 302
    assert "failed: HTTP 302" in run(watch.run_watches(w))
    hook.status = 204
    assert "part3" in run(watch.run_watches(w)) and hook.sent[-1] == hook.sent[-2]
    assert "nothing new" in run(watch.run_watches(w))
    run(w.close())


def test_watched_run_survives_pruning_and_stale_pages_go(tmp_path, monkeypatch):
    monkeypatch.setenv("WIRE_RESEARCH_KEEP", "1")
    w = make_wire(tmp_path, {"hn.algolia.com": lambda u, k: fetched({"hits": [story(1)]}, url=u)})
    w.store.add_watch("agent web access", sources="hackernews")
    run(watch.run_watches(w))
    for topic in ("wire agent", "web access"):
        run(w.research(topic, platforms=["hn"], depth="quick", store=True))
        folder = w.library.build()
    assert [r["id"] for r in w.store.runs()] == [3, 1]
    assert sorted(p.stem for p in (folder / "runs").glob("*.html")) == ["1", "3"]
    run(w.close())


def test_html_export_links():
    page_ = brief.md_to_html('[a](https://x.example/?x=1&y=2) [b](https://x.example/"onclick=1)')
    assert 'href="https://x.example/?x=1&amp;y=2"' in page_ and '"onclick' not in page_
    assert (
        brief._title("[PDF] Paper\n](https://evil.example) x")
        == "(PDF) Paper )(https://evil.example) x"
    )
