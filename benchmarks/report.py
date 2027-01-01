"""Turn results.jsonl into Markdown tables: python benchmarks/report.py OUT_DIR

A read that failed counts as a failure, keeps none of the facts, and is left out of the token and
speed figures. Every table says how many reads it covers. Reads that ran into an anonymous quota this
benchmark had used up itself are left out for every tool, and counted under "Not counted".
"""

import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path


def p90(values: list[float]) -> float:
    return st.quantiles(values, n=10, method="inclusive")[-1] if len(values) > 1 else values[0]


def spread(values: list[float], digits: int = 0) -> str:
    if not values:
        return "- | - | -"
    figures = (st.mean(values), st.median(values), p90(values))
    return " | ".join(f"{x:,.{digits}f}" for x in figures)


def per_1000(rows: list[dict]) -> float:
    """Facts kept per 1,000 tokens over all reads together, so a tiny empty answer can't win."""
    spent = sum(r["tokens"] for r in rows if not r["error"])
    return 1000 * sum(r["facts"] for r in rows if not r["error"]) / spent if spent else 0


def kept(rows: list[dict], key: str = "facts", of: int | None = None) -> float:
    total = sum(r["of"] if of is None else of for r in rows)
    return 100 * sum(r[key] for r in rows if not r["error"]) / total if total else 0


def over_quota(r: dict) -> bool:
    """GitHub's API gives 60 anonymous requests an hour; Jina blocks the address with a 401."""
    if r["tool"].startswith("agent-wire"):
        return bool(r["error"]) and r["page"].startswith("GitHub ")
    return r["tool"] == "Jina Reader" and r["error"] == "HTTP 401"


def main() -> None:
    lines = (Path(sys.argv[1]) / "results.jsonl").read_text(encoding="utf-8").splitlines()
    every = [json.loads(line) for line in lines]
    rows = [r for r in every if not over_quota(r)]
    whole = [r for r in rows if not r["ask"]]
    tools = list(dict.fromkeys(r["tool"] for r in sorted(whole, key=lambda r: r["tool"])))
    pages = list(dict.fromkeys(r["page"] for r in whole))
    cell = defaultdict(list)
    for r in whole:
        cell[r["page"], r["tool"]].append(r)
    scored = [p for p in pages if cell[p, tools[0]][0]["of"]]
    good = {k: [r for r in v if not r["error"]] for k, v in cell.items()}
    shared = [p for p in scored if all(good[p, t] for t in tools)]

    print("## All pages\n")
    print(
        "| Tool | Reads | Failed | Not counted | Tokens mean | median | p90 | ms mean | median | p90 |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|")
    for t in tools:
        mine = [r for r in whole if r["tool"] == t]
        ok = [r for r in mine if not r["error"]]
        out = sum(r["tool"] == t and not r["ask"] and over_quota(r) for r in every)
        print(f"| {t} | {len(mine)} | {len(mine) - len(ok)} | {out} | {spread([r['tokens'] for r in ok])} "
              f"| {spread([r['ms'] for r in ok])} |")  # fmt: skip

    for title, names in (("All pages with facts (a failed read keeps none)", scored),
                         ("Only pages every tool could read", shared)):  # fmt: skip
        print(f"\n## {title}: {len(names)} pages\n")
        print("| Tool | Facts kept | Tokens per read, mean | Facts per 1,000 tokens |")
        print("|---|---|---|---|")
        for t in tools:
            mine = [r for p in names for r in cell[p, t]]
            used = [r["tokens"] for r in mine if not r["error"]]
            mean = f"{st.mean(used):,.0f}" if used else "-"
            print(f"| {t} | {kept(mine):.0f}% | {mean} | {per_1000(mine):.2f} |")

    asked = [r for r in rows if r["ask"]]
    print("\n## One question per page: is the answer in the output?\n")
    print("| Tool | Answered | Tokens per read, mean |\n|---|---|---|")
    need = {r["page"]: r["of"] for r in asked}
    for t in tools:
        for label, mine, key in ((f"{t}, given the question", asked, "facts"),
                                 (f"{t}, whole page", whole, "answered")):  # fmt: skip
            mine = [r for r in mine if r["tool"] == t and r["page"] in need]
            if not mine:
                continue
            hit = sum(r[key] == need[r["page"]] for r in mine if not r["error"])
            used = [r["tokens"] for r in mine if not r["error"]]
            mean = f"{st.mean(used):,.0f}" if used else "-"
            print(f"| {label} | {hit} of {len(mine)} | {mean} |")

    print("\n## By page (medians; facts kept; failed reads)\n")
    print("| Page | " + " | ".join(tools) + " |\n" + "|---" * (len(tools) + 1) + "|")
    for p in pages:
        out = []
        for t in tools:
            all_, ok = cell[p, t], good[p, t]
            if not ok:
                out.append(f"failed: {all_[0]['error'][:60]}".replace("|", "/").replace("\n", " "))
                continue
            text = f"{st.median(r['tokens'] for r in ok):,.0f}"
            if ok[0]["of"]:
                text += f", {st.mean(r['facts'] for r in ok):.1f} of {ok[0]['of']}"
            text += f", {st.median(r['ms'] for r in ok):,.0f} ms"
            if len(ok) < len(all_):
                text += f", {len(all_) - len(ok)} failed"
            out.append(text)
        print(f"| {p} | " + " | ".join(out) + " |")


if __name__ == "__main__":
    main()
