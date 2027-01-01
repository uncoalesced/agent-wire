"""Install agent-wire into agent clients, keeping config, cache and vault inside each client's folder.

Existing configs are merged, never clobbered: other servers and keys survive, a file that isn't
valid JSON/TOML is refused instead of overwritten, and re-running is idempotent. Every write is
atomic, and a file whose content changes is copied to `<name>.bak` first (once per run); a file
that would not change is left alone.
"""

import json
import os
import re
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from importlib import metadata, resources
from pathlib import Path
from urllib.parse import unquote, urlsplit

from agent_wire import __version__

SERVER = "agent_wire"
CLIENTS = ("claude-code", "codex", "hermes", "antigravity", "claude-desktop", "peridot", "cursor",
           "windsurf", "vscode", "roo", "gemini", "kiro", "copilot", "copilot-cli")  # fmt: skip
# Hosted connectors write no files: they print the values for the vendor's admin console.
REMOTE_CLIENTS = ("chatgpt", "gemini-enterprise", "copilot-enterprise")
ASSETS = {
    "SKILL.md": "skills/agent-wire/SKILL.md",
    "wire-worker.md": "agents/wire-worker.md",
    "cursor_rule.mdc": "manifests/cursor_rule.mdc",
    "windsurf_rules.md": "manifests/windsurf_rules.md",
    "hermes_skill.md": "manifests/hermes_skill.md",
}


@dataclass
class Result:
    client: str
    files: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class Target:
    project: Path
    home: Path
    profile: str
    global_: bool
    dry_run: bool
    backed_up: set[Path] = field(default_factory=set)


def asset(name: str) -> str:
    """Copy bundled in the wheel, else the source checkout (editable / dev installs)."""
    packaged = resources.files("agent_wire").joinpath("assets", name)
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    return (Path(__file__).resolve().parents[3] / ASSETS[name]).read_text(encoding="utf-8")


def _body(md: str) -> str:
    """Markdown without its YAML front matter."""
    return re.sub(r"\A---\n.*?\n---\n+", "", md, flags=re.DOTALL)


def install_source() -> str | None:
    """Where uvx should fetch agent-wire from, mirroring how it was installed (PyPI: agent-wire-cli).

    A local checkout -> its path; a git install -> `git+<url>[@rev]`; a registry install -> None.
    """
    try:
        raw = metadata.distribution("agent-wire-cli").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return None
    info = json.loads(raw) if raw else {}
    url = info.get("url", "")
    if "vcs_info" in info:
        rev = info["vcs_info"].get("requested_revision")
        return f"git+{url}" + (f"@{rev}" if rev else "")
    if not url.startswith("file:"):
        return None
    path = unquote(urlsplit(url).path)
    if re.match(r"^/[A-Za-z]:", path):  # file:///E:/agent-wire on Windows
        path = path[1:]
    return str(Path(path))


def server_entry(profile: str, wire_home: Path) -> dict:
    """uvx for registry/git installs (cached env); `uv run` for a local checkout, because
    `uvx --from <path>` rebuilds the environment on every start and blows client connect timeouts."""
    src = install_source()
    tail = ["--profile", "local"] if profile == "local" else []
    env = {"WIRE_HOME": str(wire_home)}
    if src and not src.startswith("git+"):
        args = ["run", "--quiet", "--directory", src, "--frozen", "wire", "serve", *tail]
        return {"command": "uv", "args": args, "env": env}
    args = (["--from", src] if src else []) + ["agent-wire-cli", "serve", *tail]
    return {"command": "uvx", "args": args, "env": env}


# ---- file helpers -------------------------------------------------------------------------------
def _write(path: Path, text: str, t: Target, r: Result) -> None:
    if not t.dry_run:
        shown, path = path, path.resolve()  # a symlinked config stays a symlink
        path.parent.mkdir(parents=True, exist_ok=True)
        old = _read(path) if path.exists() else None
        if old != text:
            if old is not None and path not in t.backed_up:
                bak = path.with_name(path.name + ".bak")  # the file as it was before agent-wire
                shutil.copy2(path, path.with_name(path.name + ".bak2") if bak.exists() else bak)
                t.backed_up.add(path)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            if old is not None:
                shutil.copymode(path, tmp)
            os.replace(tmp, path)
        path = shown
    r.files.append(path)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig") if path.exists() else ""  # Notepad adds a BOM


def _keep_yours(entry: dict, old: object) -> dict:
    """Our command, args and WIRE_HOME; every other key and variable the user set stays."""
    if not isinstance(old, dict) or "command" not in old:
        return entry
    env = old.get("env")
    kept = {k: old[k] for k in ("tools",) if k in old}  # the tools you allowed, not ours again
    return {**old, **entry, **kept,
            "env": {**(env if isinstance(env, dict) else {}), **entry["env"]}}  # fmt: skip


def _merge_json(path: Path, section: str, entry: dict, t: Target, r: Result,
                top: dict | None = None) -> None:  # fmt: skip
    raw = _read(path).strip()
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError as e:
        raise ValueError(
            f"{path} is not plain JSON ({e.msg}); add agent_wire by hand or fix the file"
        ) from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold a JSON object")  # noqa: TRY004 - CLI reports ValueError
    data.update(top or {})
    servers = data.get(section) or {}
    if not isinstance(servers, dict):
        raise ValueError(f"{path}: {section} is not an object; add agent_wire by hand")  # noqa: TRY004
    data[section] = {**servers, SERVER: _keep_yours(entry, servers.get(SERVER))}
    _write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", t, r)


_TOML_HEADER = re.compile(r"""\s*\[\[?\s*([\w."'\- ]+?)\s*\]\]?\s*(#.*)?""")


def _toml_value(v: object) -> str:
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return json.dumps(v, ensure_ascii=False, default=str)


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[\w-]+", k, re.ASCII) else json.dumps(k, ensure_ascii=False)


def _cut_toml_server(text: str) -> tuple[str, str]:
    """(text before, text after) our table and its subtables, such as [mcp_servers.agent_wire.env].
    Comments and blank lines above the next table belong to that table, so they stay."""
    before, after, held, inside, found = [], [], [], False, False
    for line in text.splitlines(keepends=True):
        if m := _TOML_HEADER.fullmatch(line.rstrip("\n")):
            name = re.sub(r"""["'\s]""", "", m[1])
            inside = f"{name}.".startswith(f"mcp_servers.{SERVER}.")
            if not inside:
                (after if found else before).extend(held)
            found, held = found or inside, []
        if not inside:
            (after if found else before).append(line)
        elif not line.strip() or line.lstrip().startswith("#"):
            held.append(line)
        else:
            held = []
    return "".join(before), "".join(after + held)


def _merge_toml(path: Path, entry: dict, t: Target, r: Result) -> None:
    text = _read(path)
    try:
        before = tomllib.loads(text)
        servers = before.get("mcp_servers") or {}
        entry = _keep_yours(entry, servers.get(SERVER))
        block = "".join(f"{_toml_key(k)} = {_toml_value(v)}\n" for k, v in entry.items())
        head, tail = _cut_toml_server(text)
        head = head.rstrip() + "\n\n" if head.strip() else ""
        tail = "\n" + tail.lstrip("\n") if tail.strip() else ""
        text = f"{head}[mcp_servers.{SERVER}]\n{block}{tail}".rstrip() + "\n"
        after = tomllib.loads(text)  # never leave Codex a config it can't parse
    except tomllib.TOMLDecodeError as e:
        raise ValueError(
            f"{path}: merged config would not parse ({e}); add agent_wire by hand"
        ) from e
    before["mcp_servers"] = {**servers, SERVER: entry}
    if after != before:
        raise ValueError(f"{path}: cannot merge without changing other settings; add it by hand")
    _write(path, text, t, r)


def _merge_hermes_yaml(path: Path, entry: dict, t: Target, r: Result) -> None:
    text = _read(path)
    if re.search(rf"(?m)^\s+{SERVER}:\s*$", text):
        r.notes.append(f"{path} already registers {SERVER}; left unchanged")
        return
    # YAML siblings must line up, so copy the indent of the first server already there.
    text += "" if not text or text.endswith("\n") else "\n"
    child = re.search(r"(?m)^mcp_servers:[ \t]*\n(?:[ \t]*(?:#.*)?\n)*( +)\S", text)
    i = child[1] if child else "  "
    block = (f"{i}{SERVER}:\n{i}  command: {entry['command']}\n{i}  args: {json.dumps(entry['args'])}\n"
             f"{i}  env:\n{i}    WIRE_HOME: {json.dumps(entry['env']['WIRE_HOME'])}\n")  # fmt: skip
    if re.search(r"(?m)^mcp_servers:\s*$", text):
        text = re.sub(r"(?m)^mcp_servers:[ \t]*\n", lambda m: m[0] + block, text, count=1)
    elif re.search(r"(?m)^mcp_servers:", text):
        raise ValueError(f"{path}: mcp_servers uses inline YAML; add agent_wire by hand")
    else:
        text = (text.rstrip() + "\n\n" if text.strip() else "") + "mcp_servers:\n" + block
    _write(path, text, t, r)


def _desktop_dir(home: Path) -> Path:
    if sys.platform == "win32":
        roaming = (
            Path(os.environ["APPDATA"])
            if os.environ.get("APPDATA") and home == Path.home()
            else home / "AppData" / "Roaming"
        )
        return roaming / "Claude"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude"
    return home / ".config" / "Claude"


# ---- clients ------------------------------------------------------------------------------------
def _claude_code(t: Target, r: Result) -> None:
    base = (t.home if t.global_ else t.project) / ".claude"
    entry = server_entry(t.profile, base / ".wire")
    _merge_json(
        t.home / ".claude.json" if t.global_ else t.project / ".mcp.json", "mcpServers", entry, t, r
    )
    _write(base / "skills" / "agent-wire" / "SKILL.md", asset("SKILL.md"), t, r)
    _write(base / "agents" / "wire-worker.md", asset("wire-worker.md"), t, r)


def _codex(t: Target, r: Result) -> None:
    base = (
        t.project / ".codex"
        if not t.global_ and (t.project / ".codex").is_dir()
        else t.home / ".codex"
    )
    _merge_toml(base / "config.toml", server_entry(t.profile, base / ".wire"), t, r)
    _write(base / "skills" / "agent-wire" / "SKILL.md", asset("SKILL.md"), t, r)
    if t.profile != "local":
        r.notes.append(
            "Codex Go plan: re-run with --profile local to cap tool output at 800 tokens"
        )


def _hermes(t: Target, r: Result) -> None:
    base = t.home / ".hermes"
    _merge_hermes_yaml(base / "config.yaml", server_entry(t.profile, base / ".wire"), t, r)
    _write(base / "skills" / "agent-wire" / "SKILL.md", asset("hermes_skill.md"), t, r)


def _antigravity(t: Target, r: Result) -> None:
    user = t.home / ".gemini" / "antigravity"  # the MCP config is user-wide, so its home is too
    base = user if t.global_ else t.project / ".agent"
    entry = server_entry(t.profile, user / ".wire")
    _merge_json(user / "mcp_config.json", "mcpServers", entry, t, r)
    _write(base / "skills" / "agent-wire" / "SKILL.md", asset("SKILL.md"), t, r)
    _write(base / "agents" / "wire-worker.md", asset("wire-worker.md"), t, r)


def _claude_desktop(t: Target, r: Result) -> None:
    base = _desktop_dir(t.home)
    _merge_json(
        base / "claude_desktop_config.json",
        "mcpServers",
        server_entry(t.profile, base / ".wire"),
        t,
        r,
    )
    r.notes.append("restart Claude Desktop to load the server")


def _peridot(t: Target, r: Result) -> None:
    base = (t.home if t.global_ else t.project) / ".peridot"
    _merge_json(base / "mcp.json", "mcpServers", server_entry("local", base / ".wire"), t, r)
    r.notes.append("peridot always uses the local (8 GB VRAM) profile")


def _cursor(t: Target, r: Result) -> None:
    base = (t.home if t.global_ else t.project) / ".cursor"
    _merge_json(base / "mcp.json", "mcpServers", server_entry(t.profile, base / ".wire"), t, r)
    if not t.global_:
        _write(base / "rules" / "agent-wire.mdc", asset("cursor_rule.mdc"), t, r)


def _windsurf(t: Target, r: Result) -> None:
    base = t.home / ".codeium" / "windsurf"
    _merge_json(
        base / "mcp_config.json", "mcpServers", server_entry(t.profile, base / ".wire"), t, r
    )
    if not t.global_:
        _write(
            t.project / ".windsurf" / "rules" / "agent-wire.md", asset("windsurf_rules.md"), t, r
        )


def _vscode(t: Target, r: Result) -> None:
    base = t.project / ".vscode"
    entry = {"type": "stdio", **server_entry(t.profile, base / ".wire")}
    _merge_json(base / "mcp.json", "servers", entry, t, r)
    if t.global_:
        r.notes.append("VS Code MCP config is per-workspace; wrote .vscode/mcp.json in the project")


def _roo(t: Target, r: Result) -> None:
    base = t.project / ".roo"
    _merge_json(base / "mcp.json", "mcpServers", server_entry(t.profile, base / ".wire"), t, r)
    _write(base / "rules" / "agent-wire.md", _body(asset("SKILL.md")), t, r)


def _gemini(t: Target, r: Result) -> None:
    base = t.home / ".gemini" / "extensions" / "agent-wire"
    path = base / "gemini-extension.json"
    ours = {
        "name": "agent-wire",
        "version": __version__,
        "description": "Live web and platform access: token-compressed, privacy-firewalled.",
        "contextFileName": "GEMINI.md",
    }
    _merge_json(path, "mcpServers", server_entry(t.profile, base / ".wire"), t, r, ours)
    _write(base / "GEMINI.md", _body(asset("SKILL.md")), t, r)


def _rules() -> str:
    return _body(asset("windsurf_rules.md"))  # the same always-on usage rules, no front matter


def _kiro(t: Target, r: Result) -> None:
    base = (t.home if t.global_ else t.project) / ".kiro"
    entry = server_entry(t.profile, base / ".wire")
    _merge_json(base / "settings" / "mcp.json", "mcpServers", entry, t, r)
    _write(base / "steering" / "agent-wire.md", "---\ninclusion: always\n---\n\n" + _rules(), t, r)
    r.notes.append("tools are not auto-approved: Kiro asks before each call until you trust them")


def _copilot(t: Target, r: Result) -> None:
    """GitHub Copilot in VS Code: the MCP config is VS Code's, the rules are Copilot's."""
    _vscode(t, r)
    # A path-scoped instructions file, so a project's own copilot-instructions.md is never touched.
    text = '---\napplyTo: "**"\n---\n\n' + _rules()
    _write(t.project / ".github" / "instructions" / "agent-wire.instructions.md", text, t, r)
    r.notes.append("use Copilot Chat in agent mode; enable agent_wire in the tools picker")


def _copilot_cli(t: Target, r: Result) -> None:
    base = t.home / ".copilot"
    entry = {"type": "local", **server_entry(t.profile, base / ".wire"), "tools": ["*"]}
    _merge_json(base / "mcp-config.json", "mcpServers", entry, t, r)
    r.notes.append("restart Copilot CLI and run /mcp to see agent_wire")


def _remote(name: str, label: str, extra: str = ""):
    def write(t: Target, r: Result) -> None:
        r.notes += [
            f"{label} reaches agent-wire over HTTPS; nothing is written to disk",
            "server URL: https://<your-host>/mcp   transport: streamable HTTP",
            "start it (token from WIRE_TOKEN, 16+ characters): "
            + "uvx agent-wire-cli serve --transport http --remote --port 8765 "
            "--allowed-host <your-host>",
            "remote mode is anonymous only: no wire_me, no vault, no private addresses",
            "never expose it publicly without authentication: set a token or put OAuth in front",
        ]
        if extra:
            r.notes.append(extra)

    write.__name__ = f"_{name}"
    return write


WRITERS = {
    "claude-code": _claude_code, "codex": _codex, "hermes": _hermes, "antigravity": _antigravity,
    "claude-desktop": _claude_desktop, "peridot": _peridot, "cursor": _cursor,
    "windsurf": _windsurf, "vscode": _vscode, "roo": _roo, "gemini": _gemini, "kiro": _kiro,
    "copilot": _copilot, "copilot-cli": _copilot_cli,
    "chatgpt": _remote("chatgpt", "ChatGPT"),
    "gemini-enterprise": _remote("gemini-enterprise", "Gemini Enterprise",
                                 "Gemini Enterprise needs OAuth 2.0 and a publicly trusted certificate"),
    "copilot-enterprise": _remote("copilot-enterprise", "Microsoft 365 Copilot / Copilot Studio",
                                  "add it in Copilot Studio as an MCP connector (streamable HTTP, "
                                  "bearer or OAuth); your tenant's admin controls who can use it"),
}  # fmt: skip


def detect(project: Path, home: Path) -> list[str]:
    markers = {
        "claude-code": [project / ".claude", home / ".claude"],
        "codex": [project / ".codex", home / ".codex"],
        "hermes": [home / ".hermes"],
        "antigravity": [project / ".agent", home / ".gemini" / "antigravity"],
        "claude-desktop": [_desktop_dir(home)],
        "peridot": [project / ".peridot"],
        "cursor": [project / ".cursor", home / ".cursor"],
        "windsurf": [project / ".windsurf", home / ".codeium" / "windsurf"],
        "vscode": [project / ".vscode"],
        "roo": [project / ".roo"],
        "gemini": [home / ".gemini" / "extensions"],
        "kiro": [project / ".kiro", home / ".kiro"],
        "copilot": [project / ".github" / "copilot-instructions.md"],
        "copilot-cli": [home / ".copilot"],
    }
    return [c for c, paths in markers.items() if any(p.exists() for p in paths)] or ["claude-code"]


def install(client: str, *, project: Path, home: Path, profile: str = "standard",
            global_: bool = False, dry_run: bool = False) -> list[Result]:  # fmt: skip
    if client == "all":
        names = list(CLIENTS)
    elif client == "auto":
        names = detect(project, home)
    elif client in WRITERS:
        names = [client]
    else:
        raise ValueError(
            f"unknown client {client!r}; choose auto, all, or one of: "
            f"{', '.join(CLIENTS + REMOTE_CLIENTS)}"
        )
    target = Target(project, home, profile, global_, dry_run)
    results = []
    for name in names:
        r = Result(name)
        try:
            WRITERS[name](target, r)
        except (ValueError, OSError) as e:  # one locked or odd file must not stop the others
            if len(names) == 1:
                raise ValueError(str(e)) from e
            r.error = str(e)
        results.append(r)
    return results
