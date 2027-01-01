"""Files that grow, configs we merge into, and the self-test on a fresh machine."""

import asyncio
import json
import sqlite3
import threading
import time
import tomllib

import pytest
from test_installer import dirs, entry_of, install  # noqa: F401 - dirs is a fixture

from agent_wire import selftest as st
from agent_wire.auth.rate_limiter import RateLimiter
from agent_wire.cache import sqlite_ledger
from agent_wire.channels import MODULES
from agent_wire.compression import bm25_slicer
from agent_wire.installers import client_installer as ci
from agent_wire.selftest.live import PROBES
from agent_wire.shield import events as ev
from agent_wire.shield.ledger import KEEP_DAYS, AlertLedger

# ---- files that grow -----------------------------------------------------------------------------


def test_route_cache_keeps_the_newest_hosts(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_ledger, "MAX_ROUTES", 3)
    led = sqlite_ledger.Ledger(tmp_path / "c.db")
    for i in range(6):
        led.set_winning_stage(f"h{i}.com", 1)
    led.set_winning_stage("h3.com", 2)
    assert sorted(led.routes()) == [("h3.com", 2), ("h4.com", 1), ("h5.com", 1)]


def alert(days_old=0.0):
    return ev.Alert(
        "inbound-html", "r", ev.T1, "t", ev.STRIPPED, ts=time.time() - days_old * 86_400
    )


def test_old_alerts_are_dropped_and_the_chain_still_checks(tmp_path):
    led = AlertLedger(tmp_path / "a.db")
    led.add_many([alert(KEEP_DAYS + 2), alert(KEEP_DAYS + 1), alert(1)])
    assert [r["id"] for r in led.after(0)] == [3] and led.verify() == (True, None)
    led.add(alert())
    assert led.verify() == (True, None)
    with led._db as db:
        db.execute("UPDATE alerts SET snippet = 'edited' WHERE id = 3")
    assert led.verify() == (False, 3)


def test_when_every_alert_is_old_the_last_one_anchors_the_next(tmp_path):
    led = AlertLedger(tmp_path / "a.db")
    led.add_many([alert(KEEP_DAYS + 2), alert(KEEP_DAYS + 1)])
    led.add(alert(KEEP_DAYS + 1))
    assert [r["id"] for r in led.after(0)] == [3] and led.verify() == (True, None)


def test_a_database_another_server_is_opening_is_waited_for(tmp_path):
    path = tmp_path / "c.db"
    other = sqlite3.connect(path, check_same_thread=False)
    other.execute("BEGIN EXCLUSIVE")
    threading.Timer(0.3, other.rollback).start()
    sqlite_ledger.open_wal(path, timeout=0).close()


def test_pacing_works_from_any_event_loop():
    limiter = RateLimiter(interval=0.01, jitter=(0, 0))

    async def burst():
        await asyncio.gather(*(limiter.wait("x.com") for _ in range(3)))

    asyncio.run(burst())
    asyncio.run(burst())


# ---- installers ----------------------------------------------------------------------------------


def test_hermes_lines_up_with_the_servers_already_there(dirs):  # noqa: F811
    cfg = dirs[1] / ".hermes/config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("model: x\nmcp_servers:\n    # mine\n    github:\n        command: npx\n")
    install("hermes", dirs)
    lines = cfg.read_text().splitlines()
    assert lines[:3] == ["model: x", "mcp_servers:", "    agent_wire:"]
    assert lines[3].startswith("      command:") and lines[-3:] == [
        "    # mine", "    github:", "        command: npx"]  # fmt: skip


CODEX = """model = "gpt"

[mcp_servers.agent_wire]
command = "old"
startup_timeout_sec = 30

[mcp_servers.agent_wire.env]
WIRE_HOME = "old"
MY_KEY = "é"

# about github
[mcp_servers.github]
command = "npx"
"""


@pytest.mark.parametrize("text", [CODEX, CODEX.replace("agent_wire", '"agent_wire"')])
def test_codex_config_with_subtables_is_updated(dirs, text):  # noqa: F811
    cfg = dirs[1] / ".codex/config.toml"
    cfg.parent.mkdir()
    cfg.write_text(text, encoding="utf-8")
    install("codex", dirs)
    out = cfg.read_text(encoding="utf-8")
    data = tomllib.loads(out)
    ours = data["mcp_servers"]["agent_wire"]
    assert ours["env"] == {"WIRE_HOME": str(cfg.parent / ".wire"), "MY_KEY": "é"}
    assert ours["command"] != "old" and ours["startup_timeout_sec"] == 30
    assert data["mcp_servers"]["github"] == {"command": "npx"} and data["model"] == "gpt"
    assert "# about github\n[mcp_servers.github]" in out
    install("codex", dirs)
    assert cfg.read_text(encoding="utf-8") == out


def test_codex_shape_we_cannot_merge_is_left_alone(dirs):  # noqa: F811
    cfg = dirs[1] / ".codex/config.toml"
    cfg.parent.mkdir()
    cfg.write_text('mcp_servers.agent_wire.command = "x"\n')
    with pytest.raises(ValueError, match="by hand"):
        install("codex", dirs)
    assert cfg.read_text() == 'mcp_servers.agent_wire.command = "x"\n'


def test_json_merge_keeps_your_variables_and_reads_a_bom(dirs):  # noqa: F811
    cfg = dirs[0] / ".roo/mcp.json"
    cfg.parent.mkdir()
    mine = {
        "command": "old",
        "env": {"MY_KEY": "1", "WIRE_HOME": "old"},
        "alwaysAllow": ["wire_read"],
    }
    cfg.write_text(json.dumps({"mcpServers": {"agent_wire": mine}}), encoding="utf-8-sig")
    install("roo", dirs)
    e = entry_of(cfg)
    assert e["env"] == {"MY_KEY": "1", "WIRE_HOME": str(cfg.parent / ".wire")}
    assert e["command"] != "old" and e["alwaysAllow"] == ["wire_read"]


def test_one_bad_config_does_not_stop_the_rest(dirs, monkeypatch):  # noqa: F811
    for d, text in ((".roo", '{"mcpServers": null}'), (".vscode", '{"servers": []}')):
        (dirs[0] / d).mkdir()
        (dirs[0] / d / "mcp.json").write_text(text)

    def locked(t, r):
        raise PermissionError("locked")

    monkeypatch.setitem(ci.WRITERS, "cursor", locked)
    by = {r.client: r for r in install("all", dirs)}
    assert by["cursor"].error == "locked" and not by["roo"].error and by["copilot-cli"].files
    with pytest.raises(ValueError, match="locked"):
        install("cursor", dirs)


def test_linked_config_stays_a_link(dirs):  # noqa: F811
    real, link = dirs[1] / "dotfiles.json", dirs[1] / ".claude.json"
    real.write_text("{}")
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("this account may not create links")
    install("claude-code", dirs, global_=True)
    assert link.is_symlink() and entry_of(real)


# ---- selftest ------------------------------------------------------------------------------------


def test_offline_counting_never_downloads(tmp_path, monkeypatch):
    tried = []

    def download(name):
        tried.append(name)
        raise OSError("no network")

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("WIRE_OFFLINE", "1")
    monkeypatch.setattr(bm25_slicer.tiktoken, "get_encoding", download)
    bm25_slicer._encoding.cache_clear()
    try:
        assert not bm25_slicer.exact_tokens()
        (r, iso) = st.run(only="compression", home=tmp_path / "home")
        assert (r.status, iso.status) == ("degraded", "ok") and not tried
    finally:
        bm25_slicer._encoding.cache_clear()


def test_tiktoken_still_names_its_file_the_way_we_look_for_it(tmp_path, monkeypatch):
    from tiktoken import load

    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(load, "read_file", lambda url: b"x")
    load.read_file_cached(
        "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
    )
    assert [p.name for p in tmp_path.iterdir()] == [bm25_slicer._BPE_FILE]


def test_only_live_needs_live():
    with pytest.raises(ValueError, match="--live"):
        st.run(only="live")


def test_every_channel_has_a_live_probe_or_a_reason():
    assert set(PROBES) == set(MODULES)
