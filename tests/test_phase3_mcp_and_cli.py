# -*- coding: utf-8 -*-
"""Phase 3 tests: stdio MCP Server JSON-RPC 2.0 protocol, all 6 tools, and CLI."""
from __future__ import annotations

import json
import os
import subprocess
import sys

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import BootstrapConfig, SharedRules, VaultMeta


def _seed_mcp_env(tmp_path):
    priv = tmp_path / "priv"
    sync = tmp_path / "vault"
    priv.mkdir()
    sync.mkdir()
    boot = tmp_path / "local_bootstrap.json"
    cfg = BootstrapConfig.load_or_init(str(boot), str(priv), str(sync))
    owner = "wxid_owner"
    VaultMeta.init_or_verify(cfg.events_root(), owner, cfg.device_id)
    rules = SharedRules()
    rules.save(cfg.events_root())

    acc_priv = cfg.private_account_dir(owner)
    os.makedirs(acc_priv, exist_ok=True)
    with ArchiveDB(os.path.join(acc_priv, "archive.db")) as db:
        db.ingest_events(
            [
                {
                    "v": 2, "ev": "session_meta", "device_id": cfg.device_id,
                    "session_wxid": "filehelper", "display_name": "文件传输助手",
                    "proposed_stable_dir": "文件传输助手", "is_group": 0, "observed_at": 1000,
                },
                {
                    "v": 2, "ev": "session_meta", "device_id": cfg.device_id,
                    "session_wxid": "noise@chatroom", "display_name": "水群",
                    "proposed_stable_dir": "水群", "is_group": 1, "observed_at": 1000,
                },
                {
                    "v": 2, "ev": "msg", "device_id": cfg.device_id,
                    "session_wxid": "filehelper", "msg_uid": "svr:1001", "server_id": 1001,
                    "create_time": 1795852800, "sort_seq": 1, "sender_wxid": owner,
                    "sender_name": "我", "canonical_sender_name": "我",
                    "is_sender": 1, "msg_type": 1, "kind": "text", "text": "前文：准备部署服务",
                },
                {
                    "v": 2, "ev": "msg", "device_id": cfg.device_id,
                    "session_wxid": "filehelper", "msg_uid": "svr:1002", "server_id": 1002,
                    "create_time": 1795852860, "sort_seq": 2, "sender_wxid": owner,
                    "sender_name": "我", "canonical_sender_name": "我",
                    "is_sender": 1, "msg_type": 49, "kind": "file",
                    "text": "[文件] api.env (128 B)",
                    "file_name": "api.env",
                    "file_local_path": r"D:\dummy\api.env",
                    "file_content": "API_TOKEN=Tok998877\n# 生产环境密码配置\n",
                },
                {
                    "v": 2, "ev": "msg", "device_id": cfg.device_id,
                    "session_wxid": "filehelper", "msg_uid": "svr:1003", "server_id": 1003,
                    "create_time": 1795852920, "sort_seq": 3, "sender_wxid": owner,
                    "sender_name": "我", "canonical_sender_name": "我",
                    "is_sender": 1, "msg_type": 1, "kind": "text", "text": "后文：部署完成",
                },
                {
                    "v": 2, "ev": "msg", "device_id": cfg.device_id,
                    "session_wxid": "noise@chatroom", "msg_uid": "svr:2001", "server_id": 2001,
                    "create_time": 1795852950, "sort_seq": 1, "sender_wxid": "wxid_other",
                    "sender_name": "路人", "canonical_sender_name": "路人",
                    "is_sender": 0, "msg_type": 1, "kind": "text", "text": "水群里的密码讨论",
                },
            ],
            rules,
            owner,
        )
    return str(boot)


def test_mcp_stdio_server_subprocess_protocol(tmp_path):
    boot = _seed_mcp_env(tmp_path)
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_sessions", "arguments": {"tier": "primary"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "search_messages", "arguments": {"query": "密码", "tier": "primary"}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "search_messages", "arguments": {"query": "密码", "tier": "all"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_file_record", "arguments": {"session_wxid": "filehelper", "msg_uid": "svr:1002"}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "get_session_timeline", "arguments": {"session_wxid": "filehelper", "limit": 10}}},
        {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "get_sync_status", "arguments": {}}},
    ]
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "wxmemsync.mcp_server.server", "--bootstrap", boot],
        input="\n".join(json.dumps(r, ensure_ascii=False) for r in reqs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    resps = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
    by_id = {r["id"]: r for r in resps}

    assert by_id[1]["result"]["serverInfo"]["name"] == "wxmemsync"
    assert by_id[2]["result"] == {}
    tool_names = [t["name"] for t in by_id[3]["result"]["tools"]]
    assert set(tool_names) == {
        "list_sessions", "search_messages", "get_message_context",
        "get_session_timeline", "get_file_record", "get_sync_status",
    }

    def tool_json(rid):
        item = by_id[rid]["result"]
        assert item["isError"] is False
        return json.loads(item["content"][0]["text"])

    sess = tool_json(4)
    assert sess["count"] == 1 and sess["sessions"][0]["session_wxid"] == "filehelper"

    s_pri = tool_json(5)
    assert s_pri["count"] == 1
    anchor_id = s_pri["results"][0]["id"]

    s_all = tool_json(6)
    assert s_all["count"] == 2

    frec = tool_json(7)
    assert frec["file_name"] == "api.env" and "Tok998877" in frec["file_content"]

    tl = tool_json(8)
    assert tl["count"] == 3

    st = tool_json(9)
    assert st["stats"]["messages"] == 4

    # Second call for get_message_context using discovered anchor_id
    ctx_req = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "get_message_context",
            "arguments": {"session_wxid": "filehelper", "anchor_id": anchor_id, "before": 1, "after": 1},
        },
    }
    proc2 = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "wxmemsync.mcp_server.server", "--bootstrap", boot],
        input=json.dumps(ctx_req) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    ctx_resp = json.loads(proc2.stdout.strip())
    ctx_data = json.loads(ctx_resp["result"]["content"][0]["text"])
    assert ctx_data["count"] == 3
    assert "前文" in ctx_data["messages"][0]["text"]
    assert "后文" in ctx_data["messages"][2]["text"]


def test_cli_subcommands(tmp_path):
    boot = _seed_mcp_env(tmp_path)
    for args in (
        ["status"],
        ["sessions", "--tier", "primary"],
        ["search", "Tok998877"],
        ["scan-orphans"],
    ):
        r = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "wxmemsync.mcp_server.cli", "--bootstrap", boot, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert r.returncode == 0, f"{args} failed: {r.stderr}"
        data = json.loads(r.stdout)
        assert isinstance(data, dict)
