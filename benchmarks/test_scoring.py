"""Run with: python -m pytest benchmarks/test_scoring.py"""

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
