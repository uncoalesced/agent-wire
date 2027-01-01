"""Token, quality and speed benchmark: plain fetch, Jina Reader and agent-wire releases.

    python benchmarks/run.py OUT_DIR --wire 0.2.5=PYTHON --wire 0.2.6=PYTHON [--runs 5]

Each PYTHON is an interpreter that has that agent-wire version installed. Every result is kept in
OUT_DIR/results.jsonl, failures included; `report.py` turns that file into the tables. Needs the
network. Pages are read one at a time, and the order of the tools changes from page to page.
"""

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path

import tiktoken
from curl_cffi import requests
from facts import PAGES

HERE = Path(__file__).parent
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0.0.0 Safari/537.36")  # fmt: skip
ASK_TOKENS = 1000
JINA_GAP_S = 3.5  # the free endpoint allows 20 requests a minute
_TAGS = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.DOTALL | re.IGNORECASE)
_LINK = re.compile(r"\]\((?:[^()\s]|\([^()\s]*\))*(?:\s+\"[^\"]*\")?\)")  # [text](url "title")
_WORD = re.compile(r"[^\W_]+")
_ENC = tiktoken.get_encoding("o200k_base")


def tokens(text: str) -> int:
    return len(_ENC.encode(text, disallowed_special=()))


def plain_words(text: str) -> str:
    """Words only, so Markdown, quotes and line breaks can't decide whether a fact is found."""
    text = unicodedata.normalize("NFKC", html.unescape(text)).casefold().replace("\u2019", "'")
    return " " + " ".join(_WORD.findall(text)) + " "


def found(facts: list, text: str, markup: bool = False) -> int:
    if markup:  # raw HTML: count a fact in the visible text, or in the JSON inside a script
        script = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), text)
        page = plain_words(_TAGS.sub(" ", text)) + plain_words(re.sub(r"\\[nrt]", " ", script))
    else:
        page = plain_words(_LINK.sub("] ", text)) + plain_words(text)
    return sum(
        any(plain_words(f) in page for f in ((fact,) if isinstance(fact, str) else fact))
        for fact in facts
    )


def get(url: str) -> dict:
    start = time.perf_counter()
    r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
    ms = round((time.perf_counter() - start) * 1000)
    return {"ms": ms, "text": r.text, "error": "" if r.ok else f"HTTP {r.status_code}"}


def plain(url: str) -> dict:
    out = get(url)
    if not out["error"] and "just a moment" in out["text"][:3000].lower():
        out["error"] = "challenge page"
    elif not out["error"] and len(plain_words(_TAGS.sub(" ", out["text"])).split()) < 20:
        out["error"] = "no text (bot check)"  # HTTP 200, but only a script
    return out


def jina(url: str) -> dict:
    time.sleep(JINA_GAP_S)
    out = get(f"https://r.jina.ai/{url}")
    if m := re.search(r"Warning: Target URL returned error (\d+)", out["text"]):
        out["error"] = f"HTTP {m[1]}"
    elif re.search(r"Warning: This page maybe requiring CAPTCHA", out["text"]):
        out["error"] = "CAPTCHA"
    return out


def wire(version: str, python: str, url: str, home: Path, *ask: str) -> dict:
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    env = {
        **os.environ,
        "WIRE_HOME": str(home),
        "WIRE_SHIELD_NOTIFY": "0",
        "TIKTOKEN_CACHE_DIR": str(home.parent / "tiktoken"),
    }
    done = subprocess.run([python, str(HERE / "read_once.py"), url, *ask], env=env, check=False,
                          capture_output=True, timeout=180)  # fmt: skip
    if done.returncode:
        return {"ms": 0, "text": "", "error": done.stderr.decode(errors="replace")[-300:]}
    out = json.loads(done.stdout)
    if out.pop("version") != version:
        raise SystemExit(f"{python} has another agent-wire than {version}")
    out["error"] = out["text"][:500] if out["text"].startswith("[WIRE | error") else ""
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("out", type=Path)
    ap.add_argument("--wire", action="append", default=[], metavar="VERSION=PYTHON")
    ap.add_argument("--runs", type=int, default=5)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    home = args.out.resolve() / "home"
    tools = {"plain fetch": plain, "Jina Reader": jina}
    for spec in args.wire:
        version, python = spec.split("=", 1)
        tools[f"agent-wire {version}"] = lambda url, *ask, v=version, p=python: wire(
            v, p, url, home, *ask
        )

    with (args.out / "results.jsonl").open("a", encoding="utf-8") as log:
        for run in range(args.runs):
            for n, page in enumerate(PAGES):
                names = list(tools)
                turn = (run + n) % len(names)
                for name in names[turn:] + names[:turn]:
                    asks = [()]
                    if name.startswith("agent-wire") and page.get("ask"):
                        asks.append((page["ask"], str(ASK_TOKENS)))
                    for ask in asks:
                        try:
                            got = tools[name](page["url"], *ask)
                        except Exception as e:  # noqa: BLE001 - a failure is a result too
                            got = {"ms": 0, "text": "", "error": f"{type(e).__name__}: {e}"[:200]}
                        facts = page.get("answer" if ask else "facts", [])
                        row = {"run": run, "page": page["name"], "tool": name, "ask": bool(ask),
                               "ms": got["ms"], "tokens": tokens(got["text"]), "of": len(facts),
                               "facts": found(facts, got["text"], name == "plain fetch"),
                               "error": got["error"]}  # fmt: skip
                        if not ask:  # the same page answers the question for a whole-page tool
                            row["answered"] = found(page.get("answer", []), got["text"],
                                                    name == "plain fetch")  # fmt: skip
                        log.write(json.dumps(row, ensure_ascii=False) + "\n")
                        log.flush()
                        slug = re.sub(r"\W+", "-", f"{page['name']}-{name}{'-ask' if ask else ''}")
                        (args.out / f"{slug}-{run}.txt").write_text(got["text"], encoding="utf-8")


if __name__ == "__main__":
    main()
