"""Citation checks: [[UNSOURCED]] canaries, link probes (dead / archived / blocked / soft 404),
quoted-text checks, and whether Agent Wire ever saw the link this session."""

import asyncio
import re
import unicodedata
from bisect import bisect
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from curl_cffi.requests.exceptions import RequestException

from agent_wire.channels.tier1_global.web import extract_article
from agent_wire.engine.challenge import is_auth_wall
from agent_wire.engine.errors import WireBlockedError
from agent_wire.engine.waterfall import WireFetchError, archivable, wayback_snapshot
from agent_wire.firewall.outbound_privacy import WirePrivacyBlockError
from agent_wire.firewall.ssrf_guard import check_url

CANARY = "[[UNSOURCED]]"
CDX = "https://web.archive.org/cdx/search/cdx"
MAX_CITATIONS = 25
CONCURRENCY = 8
TIMEOUT_S = 15
MAX_TEXT = 200_000  # characters of text to check in one call
MAX_WRAP = 5  # lines a quotation may run over
_KNOWN_TYPES = frozenset(
    {"application/pdf", "application/zip", "application/octet-stream", "image/png", "image/jpeg",
     "image/gif", "image/webp", "image/svg+xml", "audio/mpeg", "video/mp4"}
)  # fmt: skip
EXCERPT_CHARS = 200
MIN_QUOTE_WORDS = 4  # shorter ones are usually a name or a term, not a quotation
MIN_QUOTE_CHARS = 12
BLOCK_STATUSES = frozenset({401, 403, 429, 503})
PRIVATE_NOTE = "private or internal address, not fetched"
LOGIN_NOTE = "redirects to a login page"
SCRIPT_NOTE = "needs JavaScript or shows a bot check, so it was not read"
SHORT_BODY = (
    400  # not-found pages say so in a line or two; longer pages that mention 404 are articles
)

_CANARY = re.compile(r"\[\[\s*unsourced\s*\]\]", re.IGNORECASE)
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# Balanced single-level brackets keep /Foo_(bar) and ?a[0]=1 whole. Chinese and Japanese
# punctuation ends a link, because the text around it has no spaces.
_CHAR = r"[^\s()<>\[\]\"'`?。，、；：！？（）「」『』【】《》…“”]"
_URL_BODY = (
    rf"https?://(?:\[[0-9a-fA-F:.]+\])?(?:{_CHAR}|\([^\s()<>]*\)|\[\d{{1,3}}\])+"
    rf"(?:\?(?:{_CHAR}|\?|\([^\s()<>]*\)|\[[^\s()<>\[\]]*\])*)?"
)
_BARE = re.compile(_URL_BODY)
_FOOTNOTE = re.compile(r"(?:\[\d{1,3}\])+$")
# Curly quotes may hold one more curly pair; straight ones are paired in order.
_CURLY = re.compile(r"“((?:[^“”]|“[^“”]*”)*)”|«([^«»]*)»|「([^「」]*)」|„([^„“”]*)[“”]")
_LIST_ITEM = re.compile(r"\s*(?:[-*+>#|]|\d+[.)])(?:\s|$)")
_TRAILING = ".,;:!?*_'\""
_GONE = (
    r"page\b[^.\n]{0,40}?\b(?:not found|not be found|(?:does not|doesn['’]t|no longer) exists?)"
    r"|(?:can['’]?t|cannot|could not|couldn['’]t|unable to) find (?:that|the|this|your) page"
    r"|page you (?:requested|are looking for|were looking for)"
    r"|no longer available|has been removed"
    r"|страница не найдена|página no encontrada|page introuvable|seite (?:wurde )?nicht gefunden"
    r"|页面不存在|ページが見つかりません"
)
_SOFT_404_TITLE = re.compile(
    rf"\b404\b|(?:^|[|\-–—:·]\s*)(?:\w+ )?not found\s*(?:$|[|\-–—:·.!])|page unavailable|{_GONE}",
    re.IGNORECASE,
)
_SOFT_404_BODY = re.compile(rf"\b404\b|{_GONE}", re.IGNORECASE)
_SOFT_404_OPENING = re.compile(_GONE, re.IGNORECASE)  # without "404", which articles use
# index.html, /home, /en/ are the home page under another name: redirecting to "/" is no bounce
_HOME_PATH = re.compile(
    r"^/?(?:index\.\w+|default\.\w+|home|[a-z]{2}(?:[-_][a-z]{2})?)?/?$", re.IGNORECASE
)


@dataclass(slots=True)
class Citation:
    url: str
    quotes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Check:
    url: str
    verdict: str  # OK, SOFT_404, ARCHIVED, DEAD, BLOCKED, UNREACHABLE, QUOTE_MISSING
    status: int | None = None
    title: str | None = None
    excerpt: str = ""
    archive: str | None = None
    missing: list[str] = field(default_factory=list)  # quotes that are not on the page
    note: str = ""
    seen: bool = True

    @property
    def bad(self) -> bool:
        return self.verdict in ("SOFT_404", "ARCHIVED", "DEAD")


def normalize_url(url: str) -> str:
    """Key for 'same link': lowercase host, no www, fragment, utm_* or trailing slash."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return url.strip()
    host = (parts.hostname or "").lower().removeprefix("www.")
    if port:
        host += f":{port}"
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if not k.lower().startswith("utm_")]
    )  # fmt: skip
    return urlunsplit(("https", host, parts.path.rstrip("/"), query, ""))


def find_urls(text: str) -> list[str]:
    return [_tidy(m) for m in _BARE.findall(text or "")]


def _tidy(url: str) -> str:
    return _FOOTNOTE.sub("", url.rstrip(_TRAILING)).rstrip(_TRAILING)


def find_canaries(text: str) -> list[str]:
    """The claim each [[UNSOURCED]] marker sits on: the last sentence before it on its line."""
    claims = []
    for line in (text or "").splitlines():
        pieces = _CANARY.split(line)
        for before in pieces[:-1]:
            sentences = [s for s in _SENTENCE_END.split(before.strip()) if s.strip()]
            claim = sentences[-1].strip(" -*•>()[]") if sentences else ""
            claims.append(claim or "(marker with no claim text on its line)")
    return claims


def _marks(line: str) -> list[int]:
    """Straight quote marks that open or close a quotation. The one in 6" is an inch mark."""
    marks = []
    for m in re.finditer('"', line):
        inch = (
            m.start()
            and line[m.start() - 1].isdigit()
            and not line[m.end() : m.end() + 1].isalnum()
        )
        if len(marks) % 2 or not inch:
            marks.append(m.start())
    return marks


def _unclosed(line: str) -> str:
    """The mark that closes the quotation this line leaves open, or ""."""
    line = _CURLY.sub("", line)
    return "”" if line.count("“") > line.count("”") else '"' if len(_marks(line)) % 2 else ""


def _lines(text: str) -> list[str]:
    """Lines of the text, with a quotation that runs over a line break put back on one line."""
    lines, out, i = (text or "").splitlines(), [], 0
    while i < len(lines):
        joined, last = lines[i], i
        if mark := _unclosed(lines[i]):
            for j in range(i + 1, min(i + MAX_WRAP, len(lines))):
                if not lines[j].strip() or _LIST_ITEM.match(lines[j]):
                    break
                if mark in lines[j]:
                    whole = " ".join(lines[i : j + 1])
                    joined, last = (joined, last) if _unclosed(whole) else (whole, j)
                    break
        out.append(joined)
        i = last + 1
    return out


def _quotes(line: str) -> list[tuple[int, int, str]]:
    """(start, end, text) of each passage long enough to be a quotation."""
    found = [(m.start(), m.end(), next(g for g in m.groups() if g is not None))
             for m in _CURLY.finditer(line)]  # fmt: skip
    line = _CURLY.sub(lambda m: " " * len(m[0]), line)  # a straight quote inside is not paired
    marks = _marks(line)
    found += [(a, b + 1, line[a + 1 : b]) for a, b in zip(marks[::2], marks[1::2], strict=False)]
    return sorted((s, e, q.strip()) for s, e, q in found if _is_quotation(q))


def _is_quotation(text: str) -> bool:
    words = _words(text)
    wide = sum(1 for w in words if len(w) == 1 and ord(w) > 0xE00)  # no spaces, denser
    return len(words) >= MIN_QUOTE_WORDS and len(text.strip()) >= (8 if wide > len(words) // 2
                                                                  else MIN_QUOTE_CHARS)  # fmt: skip


def extract_citations(text: str) -> list[Citation]:
    """Every distinct link in the text, with the quoted passages that sit on the same line."""
    out: dict[str, Citation] = {}
    taken: set[tuple[str, str]] = set()
    for line in _lines(text):
        spans = [(m.start(), m.end(), _tidy(m[0])) for m in _BARE.finditer(line)]
        for _, _, url in spans:
            out.setdefault(normalize_url(url), Citation(url))
        starts = [s[0] for s in spans]
        for start, end, quote in _quotes(line) if spans else ():
            # a quote belongs to the link nearest to it, not to every link
            at = bisect(starts, start)
            near = min(
                spans[max(at - 1, 0) : at + 1], key=lambda s: max(s[0] - end, start - s[1], 0)
            )
            key = normalize_url(near[2])
            if (key, quote) not in taken:
                taken.add((key, quote))
                out[key].quotes.append(quote)
    return list(out.values())


def unlinked_quotes(text: str) -> int:
    """Quotations on lines without a link: nothing says which source to check them against."""
    return sum(len(_quotes(line)) for line in _lines(text) if not _BARE.search(line))


# Scripts written without spaces: each character is its own token, so a match is a substring.
_UNSPACED = (
    "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff"
    "\U00020000-\U0003ffff"
)
_LINK_TARGET = re.compile(r"\]\([^()\s]*\)")
_FOOTNOTES = re.compile(r"\[\d{1,3}\]")
_DROPPED = re.compile(  # emphasis marks, escapes, apostrophes inside words, 1,000 -> 1000
    r"[*`\\\u00ad\u200b-\u200f\u2060\ufeff]|(?<![^\W_])_+|_+(?![^\W_])|(?<=\w)'(?=\w)"
    r"|(?<=\d),(?=\d{3}(?!\d))"
)
# 5*10 is not 510, and 10⁶ is not 106.
_BETWEEN_DIGITS = re.compile(r"(?<=\d)[*`\\]+(?=\d)")
_SUPER = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_POWER = re.compile(r"(?<=\d)[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+")
# Dropping the first half of "non-toxic" turns the meaning round.
_TURNED = re.compile(
    r"\b(?:non|un|in|im|dis|mis|anti|counter|never|no|not|pre|post|ex|pseudo|quasi|near|half|semi|sub)-$"
)
_GAP = re.compile(r"\[?(?:\.{3,}|…)\]?")


@lru_cache(1)
def _token() -> re.Pattern:
    marks = "".join(c for c in map(chr, range(0x300, 0xAB00)) if unicodedata.category(c)[0] == "M")
    letter = rf"(?:(?![{_UNSPACED}])[\w{marks}])"  # \w alone splits words at vowel signs
    return re.compile(
        r"(?:(?<![\w)])[-+])?(?:\d+(?:\.\d+)*|\.\d+)(?:\^[-+]?\d+)?"  # -5 is not 5, 2.0 is not 2
        r"|[$€£¥₹%‰°±≤≥≠≈=×÷]|[<>](?=\d)"
        rf"|[{_UNSPACED}]"
        rf"|{letter}+(?:(?<=\d)(?:\.\d+)+|\+\+|\#)?"
    )


def _plain(text: str) -> str:
    text = _POWER.sub(lambda m: "^" + m[0].translate(_SUPER), text)
    text = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    text = text.replace("−", "-").replace("–", "-")
    # the same words, contracted or not: isn't = is not, can't = cannot = can not
    text = text.replace("cannot", "can not").replace("can't", "can not")
    text = _FOOTNOTES.sub("", _LINK_TARGET.sub("]", re.sub(r"n't\b", " not", text)))
    return _DROPPED.sub("", _BETWEEN_DIGITS.sub(" ", text))


def _words(text: str) -> list[str]:
    return _token().findall(_plain(text))


class Page:
    """The words of a page, read once however many quotes are checked against it."""

    def __init__(self, body: str):
        text, words, at = _plain(body), [], 0
        self.turned: set[int] = set()  # where a word follows "non-" and the like
        for m in _token().finditer(text):
            if text[m.start() - 1 : m.start()] == "-" and _TURNED.search(
                text, max(m.start() - 12, 0), m.start()
            ):
                self.turned.add(at)
            words.append(m[0])
            at += len(m[0]) + 1
        self.text = f" {' '.join(words)} "

    def _cut(self, at: int, words: str) -> bool:
        """Whether the match leaves out a neighbour that changes it: non-, $ before, % after."""
        before, after = self.text[max(at - 1, 0) : at], self.text[at + len(words) + 2 :][:1]
        return (
            at in self.turned
            or (before in "$€£¥₹" and before != "" and words[0].isdigit())
            or (after in "%‰°" and after != "" and words[-1].isdigit())
        )

    def has(self, quote: str) -> bool:
        at = 0
        for part in _GAP.split(quote):
            if words := " ".join(_words(part)):
                at = self.text.find(f" {words} ", at)
                while at >= 0 and self._cut(at, words):
                    at = self.text.find(f" {words} ", at + 1)
                if at < 0:
                    return False
                at += len(words) + 1
        return True


def quote_found(quote: str, body: str) -> bool:
    """The quote's exact words sit together on the page. Case, punctuation and digit grouping do
    not count; signs, % and currency do. "..." skips text, and the parts must come in order."""
    return Page(body).has(quote)


def search_hint(url: str, title: str | None = None) -> str:
    """A wire_search query for a replacement: the page title, else the words in the URL slug."""
    parts = urlsplit(url)
    if title:
        words = title
    else:
        slug = re.sub(r"\.[a-z0-9]{2,5}$", "", parts.path, flags=re.IGNORECASE)
        words = " ".join(w for w in re.split(r"[/\-_.+%]+", slug) if w.isalpha() and len(w) > 1)
    host = (parts.hostname or "").removeprefix("www.")
    return f"{words} {host}".strip()


def readable_archive(raw: str) -> str:
    """Wayback `id_` (raw bytes) URL -> the normal page URL people can open."""
    return re.sub(r"(/web/\d{1,14})id_/", r"\1/", raw)


def _same_path(a: str, b: str) -> bool:
    return urlsplit(a).path.rstrip("/") == urlsplit(b).path.rstrip("/")


def _is_html(content_type: str, text: str) -> bool:
    return "html" in content_type or text.lstrip()[:1] == "<"


class Checker:
    def __init__(self, waterfall, pool, timeout_s: float = TIMEOUT_S):
        self.waterfall = waterfall
        self.pool = pool
        self.timeout_s = timeout_s
        self.sem = asyncio.Semaphore(CONCURRENCY)

    async def check_all(
        self, citations: list[Citation], *, check_quotes: bool = True
    ) -> list[Check]:
        return list(await asyncio.gather(*(self.check(c, check_quotes=check_quotes)
                                           for c in citations)))  # fmt: skip

    async def check(self, c: Citation, *, check_quotes: bool = True) -> Check:
        async with self.sem:
            try:
                return await self._check(c, check_quotes)
            except Exception as e:  # noqa: BLE001 - one odd page must not lose the whole report
                return Check(c.url, "UNREACHABLE", note=type(e).__name__)

    async def _check(self, c: Citation, check_quotes: bool) -> Check:
        try:
            check_url(c.url)
            # No archive fallback: a Wayback copy would hide that the original is gone.
            f = await asyncio.wait_for(
                self.waterfall.fetch(c.url, archive=False, browser=False, anonymous=True),
                self.timeout_s,
            )
        except WireBlockedError:
            # Never probed, and never sent to the archive either: the URL itself may be private.
            return Check(c.url, "BLOCKED", note=PRIVATE_NOTE)
        except WirePrivacyBlockError:
            return Check(c.url, "BLOCKED", note="a private account page, not fetched")
        except WireFetchError as e:
            m = re.search(r"HTTP (\d{3})", str(e))
            status = int(m[1]) if m else None
            if status in BLOCK_STATUSES:
                return Check(c.url, "BLOCKED", status, note="site refuses automated readers")
            if status and status < 400:
                return Check(c.url, "BLOCKED", status, note=SCRIPT_NOTE)
            if "larger than" in str(e):
                return Check(c.url, "UNREACHABLE", note="file too large to check")
            if status and status not in (404, 410):  # says nothing about the page being gone
                return Check(c.url, "UNREACHABLE", status, note=f"HTTP {status}")
            if not status and "WireDNSError" not in str(e):  # a reset or a TLS error: still there
                return Check(c.url, "UNREACHABLE", note="could not connect")
            return await self._gone(c, status, f"HTTP {status}" if status else "no such host")
        except (RequestException, TimeoutError, OSError) as e:
            note = "timed out" if isinstance(e, TimeoutError) else type(e).__name__
            return Check(c.url, "UNREACHABLE", note=note)

        if is_auth_wall(f) and not _same_path(c.url, f.url):
            return Check(c.url, "BLOCKED", f.status, note=LOGIN_NOTE)
        quotes = c.quotes if check_quotes else []
        ctype = f.content_type
        if ctype and "html" not in ctype and not ctype.startswith("text/"):
            size = f"{len(f.content) // 1024} KB"
            check = Check(c.url, "OK", f.status, excerpt=f"({ctype}, {size})")
            known = ctype if ctype in _KNOWN_TYPES else "not a text page"  # the site words the rest
            if quotes and "json" in ctype:  # readable text: check it like a page
                await self._check_quotes(check, quotes, f.text)
            elif quotes:  # PDF, images, archives: say so instead of a silent pass
                check.note = f"quote not checked: {known}"
            return check
        text = f.text
        body, info = text, {}
        if _is_html(ctype, text):  # parsing a big page takes seconds: keep the server answering
            body, info = await asyncio.to_thread(extract_article, text)
        title = (info.get("title") or "").strip() or None
        flat = " ".join(body.split())
        if self._soft_404(c.url, f.url, title, flat):
            moved = f.url and not _same_path(c.url, f.url)
            check = await self._gone(
                c,
                f.status,
                "redirected to the site's home page" if moved else "page says not found",
            )
            if check.verdict == "DEAD":
                check.verdict = "SOFT_404"
            check.title = title
            return check
        check = Check(c.url, "OK", f.status, title=title, excerpt=flat[:EXCERPT_CHARS])
        await self._check_quotes(check, quotes, body)
        return check

    @staticmethod
    async def _check_quotes(check: Check, quotes: list[str], body: str) -> None:
        def missing():
            page = Page(body)
            return [q for q in quotes if not page.has(q)]

        if quotes and (bad := await asyncio.to_thread(missing)):
            check.verdict, check.missing = "QUOTE_MISSING", bad

    @staticmethod
    def _soft_404(requested: str, final: str, title: str | None, flat: str) -> bool:
        req, fin = urlsplit(requested), urlsplit(final or requested)
        if (req.path.strip("/") and not fin.path.strip("/") and not fin.query
                and not _HOME_PATH.match(req.path)):  # fmt: skip
            return True  # a deep link bounced to the home page
        short = len(flat) < SHORT_BODY
        if title and _SOFT_404_TITLE.search(title):
            # a long page titled "How to fix a 404" is an article unless its opening says not found
            return short or bool(_SOFT_404_OPENING.search(flat[:200]))
        return short and bool(_SOFT_404_BODY.search(flat[:400]))

    async def _gone(self, c: Citation, status: int | None, note: str) -> Check:
        raw, looked = await self._wayback(c.url)
        if raw:
            return Check(c.url, "ARCHIVED", status, archive=readable_archive(raw), note=note)
        if not looked and not status:  # it may be our own network that is down
            return Check(c.url, "UNREACHABLE", note=note)
        if not looked:
            note = "; ".join(
                n for n in (note, "archive lookup failed, a copy may still exist") if n
            )
        return Check(c.url, "DEAD", status, note=note)

    async def _wayback(self, url: str) -> tuple[str | None, bool]:
        """(snapshot URL, whether the archive actually answered). The availability API is
        rate-limited and often answers empty, so the CDX index is the fallback."""
        if self.pool is None:
            return None, False
        try:
            check_url(url)  # never hand a private or internal address to a third party
        except WireBlockedError:
            return None, False
        if not archivable(url):  # nor one with a password or a signature in it
            return None, False
        try:
            if raw := await asyncio.wait_for(wayback_snapshot(self.pool, url), self.timeout_s):
                return raw, True
        except (TimeoutError, RequestException, OSError, WireFetchError):
            pass
        try:
            f = await asyncio.wait_for(
                self.pool.get(CDX, params={"url": url, "output": "json", "limit": "-1",
                                           "filter": "statuscode:200",
                                           "fl": "timestamp,original"}, impersonate=None),
                self.timeout_s,
            )  # fmt: skip
            rows = f.json() if f.ok else None
        except (TimeoutError, RequestException, OSError, ValueError, WireFetchError):
            return None, False
        if not isinstance(rows, list):
            return None, False
        if len(rows) < 2:
            return None, True  # the index answered: no capture
        ts, original = rows[-1][:2]
        return f"https://web.archive.org/web/{ts}/{original}", True


_ADVICE = {
    "OK": "",
    "QUOTE_MISSING": "the page is live but the quoted text is not on it; drop the quote or find "
    "the page that really says it",
    "BLOCKED": "the page exists but blocks automated readers, so its contents are unverified; "
    "keep it and say so",
    "ARCHIVED": "the original is gone; cite the archived copy and say the original link is dead",
    "SOFT_404": "the page no longer has this content; replace it",
    "DEAD": "the link is dead and has no archived copy; replace it",
    "UNREACHABLE": "could not reach the page (timeout or server error), so it is unverified, not "
    "dead; retry later and do not call it dead",
}

_PRIVATE_ADVICE = (
    "agent-wire does not read private or internal addresses, so this link is unverified; cite a "
    "public source, or say the claim rests on an internal page"
)


def summary(checks: list[Check], claims: list[str]) -> str:
    counts = Counter(c.verdict for c in checks)
    bits = [f"{n} {v.lower()}" for v, n in sorted(counts.items(), key=lambda kv: -kv[1])]
    out = f"{len(checks)} links" + (f": {', '.join(bits)}" if bits else "")
    if unseen := sum(1 for c in checks if not c.seen):
        out += f" | {unseen} never read via agent-wire"
    if claims:
        out += f" | {len(claims)} unsourced"
    return out


def render(
    checks: list[Check], claims: list[str], dropped: int = 0, unlinked: int = 0
) -> tuple[str, str]:
    """(report, evidence). The report holds only the agent's own text, URLs, verdicts and advice,
    so it can sit outside the untrusted block; page titles and excerpts go in `evidence`."""
    lines = []
    if claims:
        lines.append(f"## Unsourced claims ({len(claims)})")
        lines += [f"- {claim}" for claim in claims]
        lines.append(
            "→ find a source for each (wire_search), or tell the user plainly that the claim is "
            "unverified. Never invent a source to replace the marker."
        )
    if checks:
        lines += ["", "## Links"] if lines else ["## Links"]
    for c in checks:
        status = f" (HTTP {c.status})" if c.status and c.verdict != "OK" else ""
        note = c.note if c.note and c.note != f"HTTP {c.status}" else ""
        tags = [t for t in (note, "" if c.seen else "NOT SEEN") if t]
        lines.append(f"- {c.verdict}{status} {c.url}" + "".join(f" · {t}" for t in tags))
        if c.archive:
            lines.append(f"  archived copy: {c.archive}")
        lines += [f'  quote not on page: "{q[:160]}"' for q in c.missing]
        if advice := _PRIVATE_ADVICE if c.note == PRIVATE_NOTE else _ADVICE[c.verdict]:
            lines.append(f"  → {advice}")
        if c.verdict in ("DEAD", "SOFT_404"):
            lines.append(
                f'  → alternative: wire_search(query="{search_hint(c.url)}"), or ask '
                "the user / a sub-agent for a replacement. Do not drop the citation silently."
            )
    if any(not c.seen for c in checks):
        lines.append(
            "\nNOT SEEN = agent-wire never returned this link this session. If it came from "
            "memory, read it with wire_read and confirm it says what you claim before citing it."
        )
    if dropped:
        lines.append(f"\n_checked the first {MAX_CITATIONS} links; {dropped} more not checked_")
    if unlinked and checks:
        lines.append(f"\n_{unlinked} quoted passages have no link on their line: not checked_")
    if not lines:
        lines.append(
            f"No links and no {CANARY} markers found. Pass the answer text with its sources, or a "
            "list of URLs."
        )
    evidence = [
        f"- {c.url} · {c.title or 'untitled'}" + (f" · {c.excerpt}" if c.excerpt else "")
        for c in checks
        if c.title or c.excerpt
    ]
    if evidence:
        evidence.insert(
            0, "What each live page says (first lines), to confirm it matches the claim:"
        )
    return "\n".join(lines).strip(), "\n".join(evidence)
