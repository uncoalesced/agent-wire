"""`wire` CLI: serve the MCP server, run the tools from a shell, install into clients, manage logins."""

import asyncio
import os
import re
import sys
from pathlib import Path
from typing import Annotated

import typer

from agent_wire import __version__

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="agent-wire: agents wired to the live internet.",
)
auth_app = typer.Typer(no_args_is_help=True, help="Local logins for wire_me and login-only sites.")
app.add_typer(auth_app, name="auth")
watch_app = typer.Typer(no_args_is_help=True, help="Watched topics: re-run and report what's new.")
app.add_typer(watch_app, name="watch")
library_app = typer.Typer(no_args_is_help=True, help="Saved research briefs: search, list, site.")
app.add_typer(library_app, name="library")
alerts_app = typer.Typer(help="Shield alerts: prompt injections and refused requests.")
app.add_typer(alerts_app, name="alerts")

Profile = Annotated[str, typer.Option("--profile", help="standard, or local for small-VRAM models")]


def _utf8() -> None:
    # Windows consoles default to a legacy code page; output contains ★ ♥ · and CJK text.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _stdin() -> str:
    # Piped input is UTF-8 whatever the console code page says (cp1252 turns é into Ã©).
    return sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")


def _run(profile: str, fn) -> None:
    """Run fn(wire) with a Wire that is always closed; print the returned text."""
    from agent_wire.server import Wire

    _utf8()

    async def go():
        wire = Wire(profile)
        try:
            return await fn(wire)
        finally:
            await wire.close()

    typer.echo(asyncio.run(go()))


@app.command()
def serve(
    profile: Profile = "standard",
    transport: Annotated[str, typer.Option(help="stdio, http or sse")] = "stdio",
    port: int = 8765,
    code_mode: Annotated[
        bool, typer.Option(help="expose only wire_run (scripts) and wire_status")
    ] = False,
    remote: Annotated[
        bool,
        typer.Option(help="anonymous HTTPS-fronted mode for ChatGPT, Gemini Enterprise, Copilot"),
    ] = False,
    host: Annotated[
        str | None, typer.Option(help="bind address (remote mode; default 127.0.0.1)")
    ] = None,
    token: Annotated[
        str | None, typer.Option(help="require this bearer token (or set WIRE_TOKEN)")
    ] = None,
    allowed_host: Annotated[
        list[str] | None,
        typer.Option(help="public host name clients use, e.g. of your tunnel (remote mode)"),
    ] = None,
    allowed_origin: Annotated[
        list[str] | None, typer.Option(help="extra Origin to accept (remote mode)")
    ] = None,
    oauth_issuer: Annotated[
        str | None, typer.Option(help="validate OAuth JWTs from this issuer")
    ] = None,
    oauth_audience: Annotated[str | None, typer.Option(help="required `aud` of the JWT")] = None,
    jwks_uri: Annotated[str | None, typer.Option(help="https URL of the issuer's JWKS")] = None,
    jwks_file: Annotated[Path | None, typer.Option(help="local JWKS file instead of a URI")] = None,
    autonomous: Annotated[
        bool,
        typer.Option(
            help="hard call/byte budgets, loop stop and an audit log, for unattended agents"
        ),
    ] = False,
) -> None:
    """Run the MCP server (stdio by default)."""
    from agent_wire.enterprise.policy import PolicyError
    from agent_wire.server import create_server

    if remote:
        from agent_wire import remote as rm

        try:
            authenticate = rm.build_authenticator(
                token, oauth_issuer, oauth_audience, jwks_uri, jwks_file
            )
            rm.lock_down_environment()
            server = create_server(profile, code_mode=code_mode, remote=True, autonomous=autonomous)
            rm.serve_remote(server, host=host or "127.0.0.1", port=port, authenticate=authenticate,
                            allowed_hosts=allowed_host, allowed_origins=allowed_origin)  # fmt: skip
        except (rm.RemoteConfigError, PolicyError) as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2) from e
        return
    remote_only = {"--host": host, "--token": token, "--allowed-host": allowed_host,
                   "--allowed-origin": allowed_origin, "--oauth-issuer": oauth_issuer,
                   "--oauth-audience": oauth_audience, "--jwks-uri": jwks_uri,
                   "--jwks-file": jwks_file}  # fmt: skip
    if given := [flag for flag, value in remote_only.items() if value]:
        typer.echo(f"error: {', '.join(given)} only work with --remote", err=True)
        raise typer.Exit(2)
    if transport != "stdio" and os.environ.get("WIRE_TOKEN"):
        typer.echo("warning: WIRE_TOKEN is ignored without --remote; this server has no "
                   "authentication", err=True)  # fmt: skip
    try:
        server = create_server(profile, code_mode=code_mode, autonomous=autonomous)
    except PolicyError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    if transport == "stdio":
        server.run(show_banner=False)
    else:
        # No auth on these transports: bind to loopback only, never all interfaces.
        # The Host check stops a web page from reaching it through DNS rebinding.
        server.run(transport=transport, host="127.0.0.1", port=port, show_banner=False,
                   host_origin_protection=True)  # fmt: skip


@app.command()
def read(
    urls: list[str],
    query: Annotated[str | None, typer.Option("--query", "-q")] = None,
    section: str | None = None,
    no_comments: bool = False,
    max_tokens: int | None = None,
    force: bool = False,
    profile: Profile = "standard",
) -> None:
    """Read one or more URLs."""
    _run(profile, lambda w: w.read(urls, query, section, not no_comments, max_tokens, force))


@app.command()
def search(
    query: str,
    platform: Annotated[list[str] | None, typer.Option("--platform", "-p")] = None,
    limit: int = 5,
    sort: str = "relevance",
    expand: Annotated[int | None, typer.Option(help="top hits to auto-read")] = None,
    max_tokens: int | None = None,
    profile: Profile = "standard",
) -> None:
    """Search the web or platforms (reads the top hits too)."""
    _run(profile, lambda w: w.search(query, platform or ["web"], limit, sort, expand, max_tokens))


@app.command()
def feed(
    platform: str, target: str, sort: str = "hot", limit: int = 10, profile: Profile = "standard"
) -> None:
    """A subreddit, @user timeline, trending repos, market watchlist or RSS feed."""
    _run(profile, lambda w: w.feed(platform, target, sort, limit))


@app.command()
def me(
    platform: str, target: str = "latest_posts", limit: int = 5, profile: Profile = "standard"
) -> None:
    """Your own activity: latest_posts, likes, bookmarks, notifications, stats."""
    _run(profile, lambda w: w.me(platform, target, limit))


@app.command()
def status(refresh: bool = False, profile: Profile = "standard") -> None:
    """Channel health, sessions and route cache."""
    _run(profile, lambda w: w.status(refresh))


@app.command()
def install(
    client: Annotated[str, typer.Option("--client", "-c")] = "auto",
    profile: Profile = "standard",
    global_: Annotated[
        bool, typer.Option("--global", help="user-wide config instead of this project")
    ] = False,
    project: Annotated[Path, typer.Option(help="project root for project-scoped clients")] = Path(
        "."
    ),
    dry_run: bool = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="don't ask before writing")] = False,
) -> None:
    """Install into agent clients (auto, all, claude-code, codex, cursor, ...)."""
    from agent_wire.installers.client_installer import detect
    from agent_wire.installers.client_installer import install as do_install

    _utf8()
    if client == "auto" and not dry_run and not yes:
        found = detect(project.resolve(), Path.home())
        typer.echo(f"detected clients: {', '.join(found)}")
        if not typer.confirm("write agent-wire into all of them?", default=True):
            typer.echo("nothing written; pick one with --client <name>")
            raise typer.Exit(1)
    try:
        results = do_install(client, project=project.resolve(), home=Path.home(), profile=profile,
                             global_=global_, dry_run=dry_run)  # fmt: skip
    except ValueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    for r in results:
        typer.echo(f"{r.client}:")
        for f in r.files:
            typer.echo(f"  {'would write' if dry_run else 'wrote'} {f}")
        for note in r.notes:
            typer.echo(f"  note: {note}")
        if r.error:
            typer.echo(f"  FAILED: {r.error}", err=True)
    if any(r.error for r in results):
        raise typer.Exit(2)


audit_app = typer.Typer(no_args_is_help=True, help="The signed audit log of tool calls.")
app.add_typer(audit_app, name="audit")


@audit_app.command("verify")
def audit_verify(
    log: Annotated[Path | None, typer.Option(help="audit.jsonl to check")] = None,
    public_key: Annotated[str | None, typer.Option(help="hex key, or a file holding it")] = None,
) -> None:
    """Check the audit log's chain and signatures. Exit 1 if anything was altered."""
    from agent_wire.config import resolve_wire_home
    from agent_wire.enterprise.audit import verify

    home = resolve_wire_home()
    path = log or home / "audit.jsonl"
    key = public_key or str(home / "audit.pub")
    if Path(key).is_file():
        key = Path(key).read_text(encoding="ascii")
    if not path.exists():
        typer.echo(f"no audit log at {path}", err=True)
        raise typer.Exit(2)
    checked, problem = verify(path, key)
    if problem:
        typer.echo(f"TAMPERED after {checked} good lines: {problem}", err=True)
        raise typer.Exit(1)
    typer.echo(f"ok: {checked} lines, chain and signatures intact")


@audit_app.command("export")
def audit_export(
    log: Annotated[Path | None, typer.Option(help="audit.jsonl to print")] = None,
) -> None:
    """Print the audit log (JSON lines) for a SIEM or an auditor."""
    from agent_wire.config import resolve_wire_home

    path = log or resolve_wire_home() / "audit.jsonl"
    if not path.exists():
        typer.echo(f"no audit log at {path}", err=True)
        raise typer.Exit(2)
    sys.stdout.write(path.read_text(encoding="utf-8"))


@app.command()
def research(
    topic: Annotated[
        str, typer.Argument(help="topic, 'A vs B', or empty for what's trending")
    ] = "",
    days: int = 30,
    platform: Annotated[list[str] | None, typer.Option("--platform", "-p")] = None,
    mode: Annotated[str, typer.Option(help="auto, topic, compare, discover, person")] = "auto",
    depth: Annotated[str, typer.Option(help="quick, default, deep")] = "default",
    github_user: Annotated[str | None, typer.Option(help="add this GitHub user's activity")] = None,
    as_of: Annotated[str | None, typer.Option(help="end of the window, YYYY-MM-DD")] = None,
    emit: Annotated[str, typer.Option(help="md, json or html")] = "md",
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="write to this file")
    ] = None,
    save_dir: Annotated[
        Path | None, typer.Option(help="write <slug>.<ext> into this folder")
    ] = None,
    store: Annotated[bool, typer.Option(help="save the run to the local library")] = False,
    preflight: Annotated[bool, typer.Option(help="show the plan; no network")] = False,
    verify_links: Annotated[
        bool, typer.Option(help="open web/news links and mark dead ones in the brief")
    ] = True,
    max_tokens: int | None = None,
    profile: Profile = "standard",
) -> None:
    """What people said about a topic in the last N days, across sites, as one cited brief."""
    from agent_wire.server import Wire

    _utf8()

    async def go():
        wire = Wire(profile)
        try:
            return await wire.research(topic, days, platform, mode, depth, as_of, github_user, emit,
                                       store, preflight, max_tokens or 100_000,
                                       verify_links=verify_links)  # fmt: skip
        finally:
            await wire.close()

    text = asyncio.run(go())
    target = output
    if save_dir and not target:
        slug = re.sub(r"[^a-z0-9]+", "-", (topic or "trending").lower()).strip("-")[:60] or "brief"
        target = save_dir / f"{slug}-{days}d.{emit}"
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        typer.echo(f"wrote {target}")
    else:
        typer.echo(text)


@app.command()
def cite(
    source: Annotated[
        str, typer.Argument(help="answer text, a file containing it, or - for stdin")
    ] = "-",
    no_quotes: Annotated[bool, typer.Option(help="skip checking quoted text")] = False,
    profile: Profile = "standard",
) -> None:
    """Check an answer's sources: dead links, missing quotes, [[UNSOURCED]] claims."""
    try:
        is_file = len(source) < 260 and "\n" not in source and Path(source).is_file()
    except (OSError, ValueError):
        is_file = False
    if source == "-":
        text = _stdin()
    elif is_file:
        text = Path(source).read_text(encoding="utf-8")
    else:
        text = source
    _run(profile, lambda w: w.cite(text, not no_quotes))


@app.command(name="run")
def run_script(
    source: Annotated[
        str, typer.Argument(help="a .js file, or - for stdin (ignored with --eval)")
    ] = "-",
    code: Annotated[str | None, typer.Option("--eval", "-e", help="script text")] = None,
    max_tokens: int | None = None,
    profile: Profile = "standard",
) -> None:
    """Code Mode: run one JS script against wire.* and print only what it returns."""
    if code is None:
        code = _stdin() if source == "-" else Path(source).read_text(encoding="utf-8")
    _run(profile, lambda w: w.run(code, max_tokens))


@watch_app.command("add")
def watch_add(
    topic: str,
    days: int = 7,
    platform: Annotated[list[str] | None, typer.Option("--platform", "-p")] = None,
    webhook: Annotated[
        str | None, typer.Option(help="POST new findings (JSON) to this URL")
    ] = None,
) -> None:
    """Watch a topic; `wire watch run` reports what appeared since the last run."""
    from agent_wire.research.planner import normalize_sources
    from agent_wire.research.watch import check_webhook

    try:
        sources = normalize_sources(platform)
        check_webhook(webhook)
    except ValueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e

    async def add(w):
        w.store.add_watch(topic, days, ",".join(sources) if sources else None, webhook)
        return (
            f"watching {topic!r} (last {days} days"
            + (f", webhook {webhook}" if webhook else "")
            + ")"
        )

    _run("standard", add)


@watch_app.command("list")
def watch_list() -> None:
    """Watched topics."""

    async def ls(w):
        rows = w.store.watches()
        return (
            "\n".join(
                f"{r['topic']} · {r['days']}d · {r['sources'] or 'default sources'}"
                + (f" · webhook {r['webhook']}" if r["webhook"] else "")
                + (f" · last run #{r['last_run_id']}" if r["last_run_id"] else "")
                for r in rows
            )
            or "no watched topics"
        )

    _run("standard", ls)


@watch_app.command("remove")
def watch_remove(topic: str) -> None:
    """Stop watching a topic."""

    async def rm(w):
        return f"removed {topic!r}" if w.store.remove_watch(topic) else f"not watching {topic!r}"

    _run("standard", rm)


@watch_app.command("run")
def watch_run(
    topic: Annotated[str | None, typer.Argument(help="one topic, or all")] = None,
) -> None:
    """Re-run watched topics and show only new findings (schedule this with cron / Task Scheduler)."""
    from agent_wire.research.watch import run_watches

    _run("standard", lambda w: run_watches(w, topic))


@app.command()
def brief(
    period: Annotated[str, typer.Argument(help="daily or weekly")] = "daily",
    no_trending: bool = False,
) -> None:
    """Digest across every watched topic, plus what's trending; saved under the library."""
    from agent_wire.research.briefing import digest

    _run("standard", lambda w: digest(w, period, trending=not no_trending))


@library_app.command("search")
def library_search(query: str, limit: int = 10) -> None:
    """Offline search over saved briefs."""

    async def s(w):
        return w.library.search_markdown(query, limit)

    _run("standard", s)


@library_app.command("list")
def library_list(limit: int = 20) -> None:
    """Saved runs, newest first."""

    async def ls(w):
        rows = w.store.runs(limit)
        return "\n".join(f"#{r['id']} · {r['created_at'][:16]} · {r['topic']} ({r['mode']}, {r['days']}d)"
                         f" · {r['headline']}" for r in rows) or "library is empty (research --store)"  # fmt: skip

    _run("standard", ls)


@library_app.command("show")
def library_show(run_id: int) -> None:
    """Print a saved brief."""

    async def show(w):
        run = w.store.run(run_id)
        return run["markdown"] if run else f"no run #{run_id}"

    _run("standard", show)


@library_app.command("feed")
def library_feed() -> None:
    """Build WIRE_HOME/library/index.html, feed.xml (Atom) and one page per run."""

    async def build(w):
        out = w.library.build()
        return f"wrote {out / 'index.html'} and {out / 'feed.xml'}"

    _run("standard", build)


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


@auth_app.command("login")
def auth_login(
    site: str,
    from_browser: Annotated[
        bool, typer.Option("--from-browser", help="copy this site's cookies from a local browser")
    ] = False,
) -> None:
    """Save a session for one site in the encrypted vault (the only cookies agent-wire uses).

    Opens a login window (stealth extra), or with --from-browser copies the site's cookies from
    a browser you're already logged in to.
    """
    from agent_wire.auth.cookie_vault import CookieVault
    from agent_wire.config import init_wire_home

    _utf8()
    vault = CookieVault(init_wire_home())
    if from_browser:
        from agent_wire.auth import cookie_vault

        n = asyncio.run(vault.import_from_browser(site))
        if n:
            typer.echo(f"saved {n} cookies for {site}")
        elif cookie_vault.rookiepy is None:
            typer.echo(f"no {site} cookies found in Firefox. Chrome, Edge and Brave need the "
                       "browser-cookies extra: uv tool install 'agent-wire-cli[browser-cookies]'",
                       err=True)  # fmt: skip
        else:
            typer.echo(f"no {site} cookies found in local browsers")
        return
    try:
        n = asyncio.run(vault.interactive_login(site))
    except ImportError as e:
        typer.echo("wire auth login needs the stealth extra: uv tool install 'agent-wire-cli[stealth]' "
                   "&& playwright install chromium", err=True)  # fmt: skip
        raise typer.Exit(1) from e
    typer.echo(f"saved {n} cookies for {site}" if n else f"no cookies captured for {site}")


@auth_app.command("list")
def auth_list() -> None:
    """Sites with a saved session (names only, never values)."""
    from agent_wire.auth.cookie_vault import CookieVault
    from agent_wire.config import init_wire_home

    domains = CookieVault(init_wire_home()).domains()
    typer.echo("\n".join(domains) if domains else "no saved sessions")


@auth_app.command("logout")
def auth_logout(site: str) -> None:
    """Forget a saved session."""
    from agent_wire.auth.cookie_vault import CookieVault
    from agent_wire.config import init_wire_home

    removed = CookieVault(init_wire_home()).remove(site)
    typer.echo(f"removed {site}" if removed else f"no saved session for {site}")


# ---- shield alerts ------------------------------------------------------------------------------
def _alert_ledger():
    from agent_wire.config import init_wire_home
    from agent_wire.shield.ledger import AlertLedger

    return AlertLedger(init_wire_home() / "alerts.db")


def _alert_row(r: dict) -> str:
    from datetime import datetime

    from agent_wire.shield.events import TIER_NAMES, host_of, sanitize

    when = datetime.fromtimestamp(r["ts"]).strftime("%Y-%m-%d %H:%M:%S")  # local time
    # Sanitize each stored field (the database may have been edited), then pad the columns.
    where = sanitize(host_of(r["url"]) or r["channel"] or "-", 80)
    action, rule, tool = (sanitize(str(r[k]), 40) for k in ("action", "rule_id", "tool"))
    tier = TIER_NAMES.get(r["tier"], "?").upper()
    return f"#{r['id']:<4} {when}  {tier:<5}  {action:<12}  {rule:<24} {where}  {tool}"


@alerts_app.callback(invoke_without_command=True)
def alerts_list(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 20,
    all_events: Annotated[
        bool, typer.Option("--all", help="include info events (verbose mode)")
    ] = False,
) -> None:
    """Recent alerts, newest first."""
    if ctx.invoked_subcommand:
        return
    _utf8()
    rows = _alert_ledger().recent(limit, min_tier=0 if all_events else 1)
    typer.echo(
        "\n".join(_alert_row(r) for r in rows) if rows else "no alerts yet (try: wire alerts demo)"
    )


@alerts_app.command("show")
def alerts_show(alert_id: int) -> None:
    """Everything recorded about one alert, including the page text it caught."""
    from datetime import datetime

    from agent_wire.shield.events import TIER_NAMES, sanitize

    _utf8()
    r = _alert_ledger().get(alert_id)
    if r is None:
        typer.echo(f"no alert #{alert_id}", err=True)
        raise typer.Exit(1)
    when = datetime.fromtimestamp(r["ts"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    fields = [("when", when), ("tier", TIER_NAMES[r["tier"]]), ("action", r["action"]),
              ("what", r["technique"]), ("rule", r["rule_id"]), ("layer", r["layer"]),
              ("tool", r["tool"]), ("url", r["url"]), ("where", r["location"]),
              ("page text", r["snippet"]), ("decoded", r["decoded"]),
              ("chars removed", str(r["bytes_removed"] or "")), ("session", r["session_id"])]  # fmt: skip
    for k, v in fields:
        if v:
            # Stored text is already sanitized; do it again in case the database was edited.
            typer.echo(f"{k:>13}: {sanitize(str(v), 400)}")
    if r["action"] == "flagged-only":
        typer.echo("\nThis text was visible on the page, so it stayed in the quoted content the "
                   "model saw. It was marked as untrusted data, not removed.")  # fmt: skip


@alerts_app.command("tail")
def alerts_tail(interval: float = 1.0) -> None:
    """Print new alerts as they arrive (Ctrl+C to stop)."""
    import time

    _utf8()
    ledger = _alert_ledger()
    last = ledger.last_id()
    typer.echo(f"watching {ledger.path} (Ctrl+C to stop)")
    try:
        while True:
            for r in ledger.after(last):
                typer.echo(_alert_row(r))
                last = r["id"]
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


@alerts_app.command("verify")
def alerts_verify() -> None:
    """Check the alert ledger's hash chain."""
    ok, bad = _alert_ledger().verify()
    typer.echo("alert ledger intact" if ok else f"alert ledger was edited at or before #{bad}")
    if not ok:
        raise typer.Exit(1)


@alerts_app.command("demo")
def alerts_demo() -> None:
    """Run the shield on a bundled page with hidden injections and show the alerts it raises."""
    from agent_wire.config import init_wire_home
    from agent_wire.shield.demo import run_demo

    _utf8()
    text, raised = run_demo(init_wire_home())
    typer.echo("What the model receives:\n")
    typer.echo(text)
    typer.echo(f"\n{len(raised)} alerts recorded. A desktop notification was sent for the first "
               "one (others from the same site are grouped). Details: wire alerts show <id>")  # fmt: skip


@app.command()
def selftest(
    live: Annotated[
        bool, typer.Option("--live", help="Also probe every real site (needs network)")
    ] = False,
    only: Annotated[
        str | None, typer.Option("--only", help="One group or check, e.g. mcp, shield, reddit")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print results as JSON")] = False,
) -> None:
    """Check every subsystem: channels, firewall, shield, compression, cache, Code Mode, MCP."""
    import json

    from agent_wire import selftest as st

    _utf8()
    try:
        results = st.run(live=live, only=only)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2) from e
    if as_json:
        typer.echo(json.dumps({"summary": st.summary(results), "results": st.as_dicts(results)},
                              ensure_ascii=False, indent=2))  # fmt: skip
    else:
        typer.echo(st.render(results))
    if st.failed(results):
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
