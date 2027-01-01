"""Which of the sites agent-wire reads accept post-quantum key exchange: one connection to each,
offering X25519MLKEM768 and nothing else. Run: python benchmarks/pq_hosts.py"""

import asyncio

from curl_cffi import CurlOpt, CurlSslVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

HOSTS = [
    "html.duckduckgo.com",
    "search.brave.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "github.com",
    "www.reddit.com",
    "arctic-shift.photon-reddit.com",
    "api.fxtwitter.com",
    "x.com",
    "www.youtube.com",
    "hn.algolia.com",
    "news.ycombinator.com",
    "api.stackexchange.com",
    "en.wikipedia.org",
    "arxiv.org",
    "export.arxiv.org",
    "api.semanticscholar.org",
    "www.linkedin.com",
    "pypi.org",
    "registry.npmjs.org",
    "huggingface.co",
    "query1.finance.yahoo.com",
    "www.screener.in",
    "api.coingecko.com",
    "www.instagram.com",
    "www.threads.com",
    "medium.com",
    "substack.com",
    "public.api.bsky.app",
    "mastodon.social",
    "web.archive.org",
    "archive.org",
    "gamma-api.polymarket.com",
    "news.google.com",
    "www.techmeme.com",
    "api.stocktwits.com",
    "dev.to",
    "lobste.rs",
    "api.bilibili.com",
    "www.xiaohongshu.com",
    "weixin.sogou.com",
    "www.zhihu.com",
    "www.v2ex.com",
    "www.tiktok.com",
    "www.xiaoyuzhoufm.com",
    "xueqiu.com",
    "www.zhipin.com",
]


async def main() -> None:
    gate = asyncio.Semaphore(8)

    async def ask(host: str, options: dict) -> bool:
        """Whether the handshake works; what the site answers afterwards does not matter."""
        async with gate, AsyncSession() as s:
            s.curl_options = options
            try:
                await s.head(f"https://{host}/", timeout=12, allow_redirects=False)
            except RequestException as e:
                return getattr(e, "code", 0) in (18, 52, 56, 92)  # failed after the handshake
            return True

    only = {CurlOpt.SSL_EC_CURVES: "X25519MLKEM768", CurlOpt.SSLVERSION: CurlSslVersion.TLSv1_3}
    hybrid = await asyncio.gather(*(ask(h, only) for h in HOSTS))
    any_tls = await asyncio.gather(*(ask(h, {}) for h in HOSTS))
    groups = {"post-quantum": [], "classical only": [], "not reachable": []}
    for host, pq, up in zip(HOSTS, hybrid, any_tls, strict=True):
        key = "post-quantum" if pq else "classical only" if up else "not reachable"
        groups[key].append(host)
    for name, hosts in groups.items():
        print(f"{name}: {len(hosts)} of {len(HOSTS)}\n  {' '.join(hosts)}")


if __name__ == "__main__":
    asyncio.run(main())
