import asyncio
import sqlite3
import sys

import pytest

from agent_wire.auth import cookie_vault
from agent_wire.auth.browser_paths import find_cookie_stores
from agent_wire.auth.cookie_vault import CookieVault, _firefox_cookies
from agent_wire.auth.rate_limiter import RateLimiter


def touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_firefox_stores_per_platform(tmp_path):
    def found(platform, env=()):
        return [p.parent.name for p in find_cookie_stores(tmp_path, platform, dict(env))]

    roaming = tmp_path / "elsewhere"
    touch(roaming / "Mozilla/Firefox/Profiles/abc.default-release/cookies.sqlite")
    touch(tmp_path / "AppData/Roaming/zen/Profiles/z1.Default/cookies.sqlite")
    touch(tmp_path / "snap/firefox/common/.mozilla/firefox/p1.default/cookies.sqlite")
    touch(tmp_path / "Library/Application Support/Firefox/Profiles/m1/cookies.sqlite")
    assert found("win32", {"APPDATA": str(roaming)}) == ["abc.default-release"]
    assert found("win32") == ["z1.Default"]
    assert found("linux") == ["p1.default"] and found("darwin") == ["m1"]


def test_firefox_cookies_read_only(tmp_path):
    db = tmp_path / "cookies.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT, lastAccessed INT)"
        )
        conn.executemany(
            "INSERT INTO moz_cookies VALUES (?, ?, ?, ?)",
            [
                (".reddit.com", "reddit_session", "s1", 1),
                ("www.reddit.com", "token", "t1", 2),
                (".notreddit.com", "evil", "e", 3),
                (".example.com", "other", "o", 4),
            ],
        )
    assert _firefox_cookies(db, "reddit.com") == {"reddit_session": "s1", "token": "t1"}
    assert _firefox_cookies(tmp_path / "missing.sqlite", "reddit.com") == {}


def test_vault_roundtrip_is_encrypted(tmp_path):
    vault = CookieVault(tmp_path)
    vault.put("www.x.com", {"auth_token": "SUPERSECRET", "ct0": "csrf"})
    assert vault.get("x.com") == {"auth_token": "SUPERSECRET", "ct0": "csrf"}
    assert vault.domains() == ["x.com"]
    assert b"SUPERSECRET" not in (tmp_path / "vault.enc").read_bytes()
    if sys.platform == "win32":
        assert len((tmp_path / "vault.key").read_bytes()) > 32  # DPAPI-wrapped, not the raw key
    assert CookieVault(tmp_path).get("x.com")["ct0"] == "csrf"  # new instance, same key
    assert vault.remove("x.com") and vault.domains() == []


def _no_browser_reads(monkeypatch):
    def boom(reg):
        raise AssertionError(
            "browser cookie stores must only be read by `wire auth login --from-browser`"
        )

    monkeypatch.setattr(cookie_vault, "browser_cookies", boom)


def test_cookies_come_only_from_the_vault(tmp_path, monkeypatch):
    _no_browser_reads(monkeypatch)
    vault = CookieVault(tmp_path)
    assert asyncio.run(vault.cookies_for("www.bilibili.com")) == {}
    vault.put("reddit.com", {"reddit_session": "v"})
    assert asyncio.run(vault.cookies_for("old.reddit.com")) == {"reddit_session": "v"}


def test_auth_wall_never_reads_browsers(tmp_path, monkeypatch):
    from agent_wire.engine.http_pool import Fetched
    from agent_wire.engine.waterfall import Waterfall, WireFetchError

    _no_browser_reads(monkeypatch)

    class Pool:
        def __init__(self):
            self.calls = []

        async def get(self, url, *, cookies=None, **kw):
            self.calls.append(cookies)
            if "archive.org" in url:
                return Fetched(
                    url, 200, {"content-type": "application/json"}, b'{"archived_snapshots": {}}'
                )
            return Fetched(url, 401, {"content-type": "text/html"}, b"<html>log in</html>")

    pool = Pool()
    with pytest.raises(WireFetchError):
        asyncio.run(Waterfall(pool, vault=CookieVault(tmp_path)).fetch("https://www.instagram.com/natgeo/",
                                                                        channel="instagram"))  # fmt: skip
    assert all(c is None for c in pool.calls)


def test_explicit_browser_import(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        cookie_vault, "browser_cookies", lambda reg: seen.append(reg) or {"sid": "x"}
    )
    vault = CookieVault(tmp_path)
    assert asyncio.run(vault.import_from_browser("https://www.reddit.com/r/x")) == 1
    assert seen == ["reddit.com"] and vault.get("reddit.com") == {"sid": "x"}


def test_rate_limiter_paces_per_domain():
    now = [100.0]
    slept = []

    async def sleep(s):
        slept.append(s)
        now[0] += s

    limiter = RateLimiter(clock=lambda: now[0], sleep=sleep)

    async def go():
        await limiter.wait("x.com")
        await limiter.wait("reddit.com")
        await limiter.wait("x.com")

    asyncio.run(go())
    assert len(slept) == 1
    assert 2.15 <= slept[0] <= 2.65


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip():
    blob = cookie_vault._protect(b"k" * 32)
    assert blob != b"k" * 32 and cookie_vault._unprotect(blob) == b"k" * 32
