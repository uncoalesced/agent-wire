"""Query-aware BM25 + social-signal block ranking that packs the best blocks into a token budget."""

import hashlib
import math
import os
import re
from collections import Counter
from functools import cache
from pathlib import Path

import tiktoken

from agent_wire.compression.dam_formatter import format_comments
from agent_wire.config import init_wire_home, pq_only
from agent_wire.models import WireComment

HEADER_TOKENS = 200
K1, B = 1.5, 0.75
W_ACCEPTED, W_OP = 3.0, 1.5

OFFLINE_ENV = "WIRE_OFFLINE"  # set by `wire selftest`: never download the token table
# tiktoken names its cached copy after the address it came from.
_BPE_FILE = hashlib.sha1(
    b"https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken",
    usedforsecurity=False,
).hexdigest()

_WORD = re.compile(r"\w+")
_HEADING_ONLY = re.compile(r"#{1,6}\s+[^\n]*")


class ApproxEncoding:
    """Stand-in when the o200k_base file can't be loaded (first run with no network).

    Splits like BPE pre-tokenizers do (a word keeps its leading space; punctuation and other
    whitespace stand alone), then cuts long pieces into 6-character chunks. Errs a little high,
    which keeps budgets safe, and `decode(encode(t)) == t` so truncation still works.
    """

    name = "approx"
    _PIECE = re.compile(r" ?\w+|\s+|[^\w\s]")

    def encode(self, text: str, **_kw) -> list[str]:
        out = []
        for p in self._PIECE.findall(text):
            out += [p[i : i + 6] for i in range(0, len(p), 6)] if len(p) > 6 else [p]
        return out

    def decode(self, tokens: list[str]) -> str:
        return "".join(tokens)


@cache
def _encoding() -> "tiktoken.Encoding | ApproxEncoding":
    # tiktoken caches its BPE file in the OS temp dir by default; keep it in WIRE_HOME instead.
    cache_dir = init_wire_home() / "tiktoken"
    cached = Path(os.environ.setdefault("TIKTOKEN_CACHE_DIR", str(cache_dir))) / _BPE_FILE
    offline = os.environ.get(OFFLINE_ENV) == "1" or pq_only()  # tiktoken brings its own client
    if offline and not cached.is_file():
        return ApproxEncoding()
    try:
        try:
            return tiktoken.get_encoding("o200k_base")
        except FileExistsError:
            # Several first runs at once (clients starting their servers together) each download
            # the file and rename it into place; on Windows the losers' rename fails. The winner's
            # copy is there now, so read it, and drop the losers' temp files.
            for tmp in cache_dir.glob("*.tmp"):
                tmp.unlink(missing_ok=True)
            return tiktoken.get_encoding("o200k_base")
    except Exception:  # noqa: BLE001 - offline first run: budgets stay approximate, reads still work
        return ApproxEncoding()


def exact_tokens() -> bool:
    """False while token counts are approximate (the tiktoken file could not be loaded)."""
    return not isinstance(_encoding(), ApproxEncoding)


def count_tokens(text: str) -> int:
    return len(_encoding().encode(text, disallowed_special=()))


def truncate_tokens(text: str, max_tokens: int) -> str:
    tokens = _encoding().encode(text, disallowed_special=())
    return text if len(tokens) <= max_tokens else _encoding().decode(tokens[:max_tokens])


def split_blocks(text: str) -> list[str]:
    """Paragraph blocks; fenced code stays whole and a lone heading joins the block after it."""
    blocks, buf, fence = [], [], None
    for line in text.splitlines():
        stripped = line.lstrip()
        if fence:
            buf.append(line)
            if stripped.startswith(fence):
                fence = None
        elif stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            buf.append(line)
        elif not stripped:
            if buf:
                blocks.append("\n".join(buf))
                buf = []
        else:
            buf.append(line)
    if buf:
        blocks.append("\n".join(buf))

    merged, heading = [], None
    for block in blocks:
        if heading:
            block, heading = f"{heading}\n\n{block}", None
        if _HEADING_ONLY.fullmatch(block):
            heading = block
        else:
            merged.append(block)
    if heading:
        merged.append(heading)
    return merged


def bm25_scores(blocks: list[str], query: str) -> list[float]:
    terms = set(_WORD.findall(query.lower()))
    if not terms or not blocks:
        return [0.0] * len(blocks)
    docs = [Counter(_WORD.findall(b.lower())) for b in blocks]
    n = len(docs)
    avgdl = sum(sum(d.values()) for d in docs) / n or 1.0
    idf = {}
    for t in terms:
        df = sum(1 for d in docs if t in d)
        idf[t] = math.log((n - df + 0.5) / (df + 0.5) + 1)
    scores = []
    for d in docs:
        dl = sum(d.values())
        s = 0.0
        for t in terms:
            if tf := d.get(t):
                s += idf[t] * tf * (K1 + 1) / (tf + K1 * (1 - B + B * dl / avgdl))
        scores.append(s)
    return scores


MIN_CUT = 50  # tokens: less than this of an oversized item is not worth keeping


def _pack(costs: list[int], scores: list[float], budget: int) -> tuple[list[int], int | None, int]:
    """Greedy pack by score (ties keep document order), but an item too big for the whole budget is cut to
    what is left instead of dropped. Returns (kept indices, index to cut, tokens for it)."""
    kept, used = [], 0
    for i in sorted(range(len(costs)), key=lambda i: -scores[i]):
        if costs[i] > budget and budget - used >= min(MIN_CUT, budget) > 0:
            return sorted([*kept, i]), i, budget - used
        if used + costs[i] <= budget:
            kept.append(i)
            used += costs[i]
    return sorted(kept), None, 0


def slice_text(text: str, query: str | None = None, max_tokens: int = 3000) -> str:
    if count_tokens(text) <= max_tokens:
        return text
    blocks = split_blocks(text)
    if len(blocks) <= 1:
        return truncate_tokens(text, max_tokens)

    # Always keep the lead (title / TL;DR / first ~200 tokens), even if it isn't query-relevant.
    lead_budget = min(HEADER_TOKENS, max_tokens)
    costs = [count_tokens(b) + 1 for b in blocks]  # +1 for the joining blank line
    lead, used = 0, 0
    while lead < len(blocks) and used + costs[lead] <= lead_budget:
        used += costs[lead]
        lead += 1
    if lead == 0:
        # A long first block is cut to the lead size, unless the query points at it: then it
        # keeps up to the whole budget.
        relevant = bool(query) and bm25_scores(blocks, query)[0] > 0
        blocks[0] = truncate_tokens(blocks[0], max_tokens if relevant else lead_budget)
        used, lead = count_tokens(blocks[0]) + 1, 1

    rest = blocks[lead:]
    scores = bm25_scores(rest, query or "")
    room = max_tokens - used
    kept, big, left = _pack(costs[lead:], scores, room)
    if big is not None:
        rest[big] = truncate_tokens(rest[big], left - 1)
    return "\n\n".join(blocks[:lead] + [rest[i] for i in kept])


def _subtree_text(c: WireComment) -> str:
    return "\n".join([c.body, *(_subtree_text(r) for r in c.replies)])


def rank_comments(
    comments: list[WireComment], query: str | None = None, max_tokens: int = 1500
) -> list[WireComment]:
    """Keep the highest-signal top-level comment sub-trees that fit, in original order."""
    texts = [_subtree_text(c) for c in comments]
    bm = bm25_scores(texts, query or "")
    scores = [
        bm[i] + W_ACCEPTED * c.is_accepted + W_OP * c.is_op + math.log1p(max(0, c.score))
        for i, c in enumerate(comments)
    ]
    # As printed: author and score lines and the newline count too.
    costs = [count_tokens(format_comments([c])) + 1 for c in comments]
    kept, big, left = _pack(costs, scores, max_tokens)
    out = []
    for i in kept:
        c = comments[i]
        if i == big:  # keep what fits of it, then the best of its replies
            head = count_tokens(format_comments([c.model_copy(update={"body": "", "replies": []})]))
            body = truncate_tokens(c.body, max(left - head, 1))
            room = left - head - count_tokens(body)
            replies = rank_comments(c.replies, query, room) if c.replies and room > 0 else []
            c = c.model_copy(update={"body": body, "replies": replies})
        out.append(c)
    return out
