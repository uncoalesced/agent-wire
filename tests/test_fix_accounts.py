"""Tokens and saved sessions cannot be steered: GitHub paths, the privacy jail, local helpers."""

import sys
import types
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from agent_wire.auth import cookie_vault
from agent_wire.channels.tier1_global import github
from agent_wire.channels.tier2_pro import linkedin
from agent_wire.config import resolve_wire_home
from agent_wire.firewall.outbound_privacy import WirePrivacyBlockError, check_request
from agent_wire.research.planner import make_plan
from agent_wire.shield import notify

PAGE = "<html><body><p>" + "words on a page " * 20 + "</p></body></html>"


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(github, "github_token", lambda: "secret")


def authed(ctx):
    return [u for u, kw in ctx.waterfall.calls if "Authorization" in (kw.get("headers") or {})]


@pytest.mark.parametrize(
    "url",
    ["https://github.com/a/b/tree/main/../../../../user",
     "https://github.com/a/b/tree/main/%2e%2e/%2e%2e/%2e%2e/user/emails",
     "https://github.com/a/b/tree/main/%252e%252e/%252e%252e/issues",
     "https://github.com/../issues", "https://github.com/a/../../notifications",
     "https://github.com/a/b/blob/main/%2e%2e%2f%2e%2e%2f%2e%2e/c/d/main/secret.txt",
     "https://github.com/a/b/commit/..%5c..%5c..%5cuser",
     "https://raw.githubusercontent.com/a/b/main/../../../c/private/main/x"],
)  # fmt: skip
def test_github_url_cannot_climb_out_with_the_token(make_ctx, run, token, url):
    ctx = make_ctx({"": PAGE})
    run(ctx.channel("github").read(url))
    assert authed(ctx) == []


@pytest.mark.parametrize(
    "url",
    ["https://github.com/user%3Fx/b", "https://github.com/a/b%2f..%2f..",
     "https://github.com/a%2fb%2fissues/c", "https://gist.github.com/u/1%2f..%2f..%2fuser"],
)  # fmt: skip
def test_github_odd_names_are_read_as_web_pages(make_ctx, run, token, url):
    ctx = make_ctx({"": PAGE})
    run(ctx.channel("github").read(url))
    assert authed(ctx) == []


@pytest.mark.parametrize(
    "target", ["../notifications", "a/../../user", "a/b/../../..", "a/b/c", "a?b", "%2e%2e/user"]
)
def test_github_feed_targets_are_checked(make_ctx, run, token, target):
    ctx = make_ctx({"": "[]"})
    with pytest.raises(ValueError):
        run(ctx.channel("github").feed(target))
    assert ctx.waterfall.calls == []


def test_github_person_is_checked(make_ctx, run, token):
    ctx = make_ctx({"": "[]"})
    with pytest.raises(ValueError):
        run(ctx.channel("github").person("a+is:private"))
    for bad in ("a/../../user", "a b", "x?y"):
        with pytest.raises(ValueError):
            make_plan(github_user=bad)
    with pytest.raises(ValueError):
        make_plan("topic", mode="person")
    assert make_plan(github_user="@octo-cat/").github_user == "octo-cat"


def test_token_goes_to_the_raw_host_only(make_ctx, run, token):
    for host, sent in (("raw", 1), ("objects", 0), ("camo", 0)):
        ctx = make_ctx({"": "text"})
        run(ctx.channel("github").read(f"https://{host}.githubusercontent.com/a/b/main/x.txt"))
        assert len(authed(ctx)) == sent, host


def test_github_paths_are_encoded_once(make_ctx, run, token):
    ctx = make_ctx({"": "[]"})
    run(ctx.channel("github").read("https://github.com/a/.github/tree/main/my%20docs/%C3%A9"))
    (url,) = authed(ctx)
    assert unquote(urlsplit(url).path) == "/repos/a/.github/contents/my docs/é"


def test_gh_in_the_current_folder_is_ignored(monkeypatch, tmp_path):
    (tmp_path / "gh.exe").write_text("")
    monkeypatch.chdir(tmp_path)
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "WIRE_NO_GH_CLI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github.shutil, "which", lambda name: str(tmp_path / "gh.exe"))
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: pytest.fail("ran ./gh.exe"))
    github.github_token.cache_clear()
    try:
        assert github.github_token() is None
    finally:
        github.github_token.cache_clear()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows notifications")
def test_powershell_runs_by_full_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "powershell.exe").write_text("")
    argv, _ = notify._argv("t", "b")
    assert Path(argv[0]).is_absolute() and "System32" in argv[0]


# ---- privacy jail ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["https://www.reddit.com/message/inbox.json", "https://old.reddit.com/message/unread",
     "https://www.linkedin.com/messaging/thread/1", "https://www.instagram.com/direct/inbox/",
     "https://www.instagram.com/accounts/edit/", "https://x.com/settings.json",
     "https://www.instagram.com/accounts/login/../edit/", "https://x.com/i/api/1.1/dm/all.json",
     "https://www.linkedin.com/voyager/api/messaging/conversations"],
)  # fmt: skip
def test_private_paths_are_refused_with_a_session(url):
    with pytest.raises(WirePrivacyBlockError):
        check_request("GET", url, authenticated=True)


@pytest.mark.parametrize(
    "url",
    ["https://www.instagram.com/accounts/login/", "https://example.com/message/1",
     "https://example.com/direct/flights", "https://www.reddit.com/r/x/comments/1/message_to_you/",
     "https://www.reddit.com/user/me/saved.json", "https://x.com/i/api/2/notifications/all.json",
     "https://www.linkedin.com/in/someone/", "https://www.instagram.com/p/abc/embed/captioned/",
     "https://notlinkedin.com/messaging/1"],
)  # fmt: skip
def test_ordinary_paths_stay_readable_with_a_session(url):
    check_request("GET", url, authenticated=True)


def test_linkedin_job_id_is_digits():
    job = linkedin.job_id
    assert job("https://www.linkedin.com/jobs/search/?currentJobId=3945123456") == "3945123456"
    assert job("https://www.linkedin.com/jobs/search/?currentJobId=../../messaging") is None
    assert job("https://www.linkedin.com/jobs/search/") is None


def test_linkedin_guest_pages_are_anonymous(make_ctx, run):
    ctx = make_ctx({"": "<h2 class='topcard__title'>Dev</h2>"})
    run(ctx.channel("linkedin").read("https://www.linkedin.com/jobs/view/3945123456"))
    run(ctx.channel("linkedin").search("python"))
    assert [kw.get("anonymous") for _, kw in ctx.waterfall.calls] == [True, True]


# ---- vault and home ----------------------------------------------------------------------------


def test_browser_import_keeps_only_the_asked_site(monkeypatch):
    rows = [{"name": "a", "value": "1", "domain": ".x.com"},
            {"name": "b", "value": "2", "domain": ".netflix.com"}]  # fmt: skip
    monkeypatch.setattr(cookie_vault, "find_cookie_stores", list)
    fake = types.SimpleNamespace(load=lambda domains: rows)
    monkeypatch.setattr(cookie_vault, "rookiepy", fake)
    assert cookie_vault.browser_cookies("x.com") == {"a": "1"}


def test_failed_login_leaves_no_profile_behind(monkeypatch, tmp_path, run):
    class Ctx:
        pages = ()

        async def new_page(self):
            raise RuntimeError("no network")

    class Playwright:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        @property
        def chromium(self):
            return self

        async def launch_persistent_context(self, profile, **kw):
            Path(profile).mkdir(parents=True)
            return Ctx()

    api = types.ModuleType("playwright.async_api")
    api.async_playwright = Playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    with pytest.raises(RuntimeError):
        run(cookie_vault.CookieVault(tmp_path).interactive_login("example.com"))
    assert not (tmp_path / "login-profile").exists()


def test_wire_home_expands_the_home_folder(monkeypatch):
    monkeypatch.setenv("WIRE_HOME", "~/wire")
    assert resolve_wire_home() == Path.home() / "wire"
