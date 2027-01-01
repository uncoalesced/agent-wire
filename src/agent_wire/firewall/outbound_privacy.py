"""4-layer outbound privacy firewall: keeps the user's cookies, identity and PII away from the LLM."""

import ipaddress
import json
import re
from urllib.parse import unquote, urlsplit

from agent_wire.shield import events as ev


class WirePrivacyBlockError(Exception):
    pass


# Layer 1: public-first. Cookies only for wire_me, login-only endpoints, or after an auth wall.
LOGIN_REQUIRED = frozenset({"x_search", "linkedin", "xiaohongshu", "instagram"})


def should_attach_cookies(
    channel: str, *, tool: str = "wire_read", auth_wall: bool = False
) -> bool:
    return tool == "wire_me" or channel in LOGIN_REQUIRED or auth_wall


# Layer 2: method + private-path jail for cookie-bearing requests.
BLOCKED_PRIVATE_PATHS = (
    "/messages", "/dms", "/inbox", "/chat", "/settings",
    "/account", "/billing", "/payments", "/security",
    "/password", "/sessions", "/ads_manager",
)  # fmt: skip
_BLOCKED_SEGMENTS = frozenset(p.lstrip("/") for p in BLOCKED_PRIVATE_PATHS)
# Words that are private on one site and ordinary on others.
_BLOCKED_ON_HOST = {
    "reddit.com": frozenset({"message", "prefs", "room"}),
    "linkedin.com": frozenset({"messaging", "psettings", "mypreferences"}),
    "instagram.com": frozenset({"direct", "direct_v2", "accounts"}),
    "x.com": frozenset({"dm"}),
    "twitter.com": frozenset({"dm"}),
}
_LOGIN_PAGE = ["accounts", "login"]  # where an expired session lands: must read as a login wall


def _path_segments(path: str) -> tuple[set[str], list[str]]:
    """Every segment the server may see: percent-decoded until stable, `;params` and dot-segments
    resolved (as curl does), plus the raw ones, so no spelling of /settings slips past. File
    extensions are dropped (/settings.json). Also the resolved path on its own."""
    for _ in range(8):
        decoded = unquote(path)
        if decoded == path:
            break
        path = decoded
    raw = [seg.split(";")[0] for seg in path.lower().replace("\\", "/").split("/")]
    raw = [seg if seg in (".", "..") else seg.split(".")[0] or seg for seg in raw]
    resolved: list[str] = []
    for seg in raw:
        if seg == "..":
            resolved and resolved.pop()
        elif seg not in ("", "."):
            resolved.append(seg)
    return {*raw, *resolved}, resolved


def check_request(method: str, url: str, *, authenticated: bool) -> None:
    """Raise before any packet leaves if a cookie-bearing request could touch private data.

    Anonymous requests can't reach private account data, so public pages like /security
    stay readable; the jail applies whenever cookies are attached (incl. auth-wall escalation).
    """
    if not authenticated:
        return
    if method.upper() not in ("GET", "HEAD"):
        ev.record("outbound", "authenticated-write", ev.T2,
                  f"cookie-bearing {method.upper()} request", ev.REFUSED, url=url)  # fmt: skip
        raise WirePrivacyBlockError(f"authenticated {method} blocked: read-only only")
    parts = urlsplit(url)
    host, words = (parts.hostname or "").rstrip("."), _BLOCKED_SEGMENTS
    for domain, extra in _BLOCKED_ON_HOST.items():
        if host == domain or host.endswith("." + domain):
            words = words | extra
    segments, resolved = _path_segments(parts.path)
    if resolved == _LOGIN_PAGE:
        segments = segments - {"accounts"}
    if blocked := words & segments:
        ev.record("outbound", "private-path", ev.T2,
                  f"cookie-bearing request to /{min(blocked)}", ev.REFUSED, url=url)  # fmt: skip
        raise WirePrivacyBlockError(f"private account path blocked: /{min(blocked)}")


# Layer 3: drop identity keys from parsed JSON before mapping onto models.
SENSITIVE_KEYS = frozenset(
    {
        "viewer", "current_user", "self_profile", "logged_in_user",
        "email", "phone", "csrf_token", "auth_token", "session_id",
    }
)  # fmt: skip


def strip_sensitive_keys(obj):
    if isinstance(obj, dict):
        return {
            k: strip_sensitive_keys(v) for k, v in obj.items() if k.lower() not in SENSITIVE_KEYS
        }
    if isinstance(obj, list):
        return [strip_sensitive_keys(v) for v in obj]
    return obj


_LONE_SURROGATE = re.compile(
    r"\\u[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F][0-9a-fA-F]{2})"
    r"|(?<!\\u[dD][89abAB][0-9a-fA-F]{2})\\u[dD][c-fC-F][0-9a-fA-F]{2}"
)


def _no_constant(name: str):
    raise ValueError(f"bad JSON: {name}")


def loads(raw: bytes | str):
    """json.loads for text a server sent: whatever is wrong with it is a ValueError, and half an
    emoji becomes U+FFFD instead of a string that cannot be encoded later."""
    text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8-sig")
    try:
        return json.loads(_LONE_SURROGATE.sub(r"\\ufffd", text), parse_constant=_no_constant)
    except RecursionError:
        raise ValueError("bad JSON: nested too deeply") from None


def parse_json(raw: bytes | str):
    return strip_sensitive_keys(loads(raw))


# Layer 4: scrubber for reflected secrets, private IPs and (when authenticated) emails.
# Separate guarded passes: one big alternation makes `re` try every branch at every
# character, ~4x slower on a 20 KB page.
_SECRET_NAMES = (
    "auth_token", "ct0", "li_at", "jsessionid", "sessionid", "session_id", "reddit_session",
    "cf_clearance", "web_session", "sessdata", "__secure-", "__host-",
)  # fmt: skip
_SECRET = re.compile(
    r"(\bBearer\s+)[A-Za-z0-9\-._~+/]{8,}=*"
    r"|(\b(?:Set-)?Cookie:[ \t]*)[^\r\n]+"
    r"|(\b(?:auth_token|ct0|li_at|JSESSIONID|sessionid|session_id|reddit_session"
    r"|cf_clearance|web_session|SESSDATA|__Secure-[\w-]+|__Host-[\w-]+)=)[^;\s\"'&]+",
    re.IGNORECASE,
)
# Well-known API-key formats a page might quote (leaked keys in issues, pastes, docs).
# Prefixed formats only, so ordinary words and hashes stay readable.
_KEY_HINTS = (
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "sk-", "_live_", "AKIA", "ASIA",
    "xox", "AIza", "glpat-", "hf_", "npm_",
)  # fmt: skip
_API_KEY = re.compile(
    r"(?<![\w-])(?:"
    r"gh[pousr]_[A-Za-z0-9]{36,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"
    r"|sk-(?:ant-|proj-)?(?=[\w-]*\d)[A-Za-z0-9_-]{20,}"  # needs a digit: skip prose slugs
    r"|[sr]k_live_[A-Za-z0-9]{20,}"
    r"|A(?:KIA|SIA)[A-Z0-9]{16}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[A-Za-z0-9_-]{35}"
    r"|glpat-[A-Za-z0-9_-]{20,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|npm_[A-Za-z0-9]{36}"
    r")(?![\w-])"
)
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){0,10}\.[A-Za-z]{2,}\b")
# Charset-first patterns let `re` skip ahead fast; boundaries are checked in _ip_repl instead.
_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_IPV6 = re.compile(r"(?<![0-9A-Fa-f:])(?=[0-9A-Fa-f]{0,4}:)[0-9A-Fa-f:]{2,39}(?![0-9A-Fa-f:])")
SCRUB_CHUNK = 200_000  # bounds the work (and memory) of one regex pass over a huge page


def _is_private_ip(s: str) -> bool:
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return False  # times like 12:30:45, version strings, etc.
    # Loopback / 0.0.0.0 appear in every tutorial and identify nobody.
    return ip.is_private and not (ip.is_loopback or ip.is_unspecified)


def _ip_repl(m: re.Match) -> str:
    s, text = m[0], m.string
    before = text[m.start() - 1] if m.start() else " "
    after = text[m.end() : m.end() + 2] + "  "
    dotted = after[0] == "." and (after[1].isalnum() or after[1] in "._")
    if before.isalnum() or before in "._" or after[0].isalnum() or after[0] == "_" or dotted:
        return s  # part of a longer token: std::vector, 1.2.3.4.5
    colon = ":" if s.endswith(":") and not s.endswith("::") else ""  # "fd00::1: refused"
    return f"[PRIVATE_IP]{colon}" if _is_private_ip(s.removesuffix(colon)) else s


def chunks(text: str, size: int):
    """Slices of at most `size`, cut at a newline or space when there is one."""
    i = 0
    while i < len(text):
        end = min(i + size, len(text))
        if end < len(text):
            cut = max(text.rfind("\n", i, end), text.rfind(" ", i, end))
            end = cut + 1 if cut > i else end
        yield text[i:end]
        i = end


def scrub(text: str, *, authenticated: bool = False, known_secrets: tuple[str, ...] = ()) -> str:
    if len(text) > SCRUB_CHUNK:
        return "".join(scrub(c, authenticated=authenticated, known_secrets=known_secrets)
                       for c in chunks(text, SCRUB_CHUNK))  # fmt: skip
    lower = text.lower()
    if "bearer" in lower or "cookie" in lower or any(n in lower for n in _SECRET_NAMES):
        text = _SECRET.sub(lambda m: next(g for g in m.groups() if g) + "[REDACTED]", text)
    if any(h in text for h in _KEY_HINTS):
        text = _API_KEY.sub("[REDACTED]", text)
    if authenticated and "@" in text:
        text = _EMAIL.sub("[EMAIL]", text)
    text = _IPV4.sub(_ip_repl, text)
    text = _IPV6.sub(_ip_repl, text)
    for secret in known_secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text
