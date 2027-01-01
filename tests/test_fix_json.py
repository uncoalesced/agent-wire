"""stdlib json replaced orjson (unpatched memory-safety advisories): same contract on bad input."""

import pytest

from agent_wire.channels.tier1_global.rss import NotAFeed, parse_feed
from agent_wire.channels.tier1_global.x_twitter import _q
from agent_wire.firewall.outbound_privacy import loads


@pytest.mark.parametrize(
    "raw",
    [b"[" * 200_000, b'{"a": "\xff"}', b'{"a": NaN}', b"{", b"", '{"a": Infinity}'],
    ids=["nested", "bad-utf8", "nan", "cut", "empty", "infinity"],
)
def test_bad_json_is_always_a_value_error(raw):
    with pytest.raises(ValueError):
        loads(raw)


def test_half_an_emoji_can_still_be_encoded():
    got = loads(rb'{"a": "x\ud83d y", "b": "\ude00", "c": "\ud83d\ude00"}')
    assert got["c"] == "\U0001f600"
    assert got["a"].encode() and got["b"].encode()


def test_bom_is_accepted():
    assert loads(b'\xef\xbb\xbf{"a": 1}') == {"a": 1}


def test_hostile_json_feed_is_not_a_feed():
    with pytest.raises(NotAFeed):
        parse_feed(b'{"items":' + b"[" * 200_000)


def test_x_query_json_is_compact():
    assert _q({"a": 1, "b": "é"}) == "%7B%22a%22%3A1%2C%22b%22%3A%22%C3%A9%22%7D"
