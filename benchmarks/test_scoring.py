"""Run with: python -m pytest benchmarks/test_scoring.py"""

import run
from report import over_quota
from run import found


def test_markup_and_punctuation_do_not_decide():
    assert found(["28.4 BLEU"], "achieves **28.4** [BLEU](https://x.y/z) on") == 1
    titled = (
        'in both [`Window`](https://x.y/W "Window") and [`Worker`](https://x.y/a_(b) "W") contexts'
    )
    assert found(["in both Window and Worker contexts"], titled) == 1
    assert found([("3:33", "213")], "length 3:33") == 1
    assert found(["pg"], "jpgs and pngs") == 0


def test_raw_html_gets_credit_for_script_data():
    page = (
        r'<p>It <b>is</b> fast</p><script>{"d":"by Simon West\nand \u0022friends\u0022"}</script>'
    )
    assert found(["it is fast", "Simon West and friends"], page, markup=True) == 2


def test_only_used_up_quotas_are_left_out():
    def row(tool, page, error):
        return over_quota({"tool": tool, "page": page, "error": error})

    assert row("Jina Reader", "MDN Fetch API", "HTTP 401")
    assert row("agent-wire 0.2.6", "GitHub issue (uv #1495)", "[WIRE | error | ...")
    assert not row("Jina Reader", "Medium post", "HTTP 403")
    assert not row("agent-wire 0.2.6", "Reddit r/Python", "[WIRE | error | ...")
    assert not row("agent-wire 0.2.6", "GitHub issue (uv #1495)", "")


def test_a_page_without_text_is_a_failed_read(monkeypatch):
    def reply(text):
        monkeypatch.setattr(run, "get", lambda url: {"ms": 1, "text": text, "error": ""})
        return run.plain("https://x.y/")["error"]

    assert (
        reply("<title>Reddit</title><script>" + "a b " * 50 + "</script>") == "no text (bot check)"
    )
    assert reply("<p>" + "some words " * 20 + "</p>") == ""
