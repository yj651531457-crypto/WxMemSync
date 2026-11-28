# -*- coding: utf-8 -*-
"""Phase 2 tests: Syncthing monitor, key diagnostics/import, cold backup, scheduler, Web UI."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import BootstrapConfig, SharedRules, VaultMeta
from wxmemsync.service.autostart import build_autostart_command
from wxmemsync.service.cold_backup import create_cold_backup
from wxmemsync.service.key_helper import (
    get_key_diagnostics,
    import_manual_img_key,
    import_manual_keys_json,
)
from wxmemsync.service.scheduler import SyncScheduler
from wxmemsync.service.secrets import LocalSecrets, validate_loopback_url
from wxmemsync.service.syncthing import (
    SyncthingMonitor,
    _extract_syncthing_homes_from_cmdline,
    discover_local_syncthing_config,
    scan_sync_conflicts,
)
from wxmemsync.service.tray import create_tray_image
from wxmemsync.service.web_ui import LocalWebConsole


def test_loopback_enforcement_and_syncthing_monitor(tmp_path):
    with pytest.raises(ValueError):
        validate_loopback_url("http://192.168.1.50:8384")
    with pytest.raises(ValueError):
        validate_loopback_url("https://evil.example.com")
    assert validate_loopback_url("http://127.0.0.1:8384/") == "http://127.0.0.1:8384"

    sync_root = tmp_path / "vault"
    (sync_root / "_wechat_events").mkdir(parents=True)
    (sync_root / ".stversions").mkdir()
    (sync_root / ".stversions" / "old.sync-conflict-1").write_text("ignore", encoding="utf-8")
    (sync_root / "note.sync-conflict-20261128-0001-ABC.md").write_text("dup", encoding="utf-8")
    conflicts = scan_sync_conflicts(str(sync_root))
    assert conflicts == ["note.sync-conflict-20261128-0001-ABC.md"]

    class MockSt(BaseHTTPRequestHandler):
        def log_message(self, *a):
            return

        def do_GET(self):
            if self.headers.get("X-API-Key") != "secret-st":
                self.send_response(403)
                self.end_headers()
                return
            if self.path == "/rest/system/ping":
                data = {"ping": "pong"}
            elif self.path == "/rest/system/connections":
                data = {"connections": {"DEV-B": {"connected": True}, "DEV-C": {"connected": False}}}
            elif self.path == "/rest/config/folders":
                data = [{"id": "wx-vault", "path": str(sync_root)}]
            elif self.path.startswith("/rest/db/status"):
                data = {"state": "idle", "globalBytes": 1000, "needBytes": 100, "errors": 0}
            else:
                data = {}
            raw = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), MockSt)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        st = SyncthingMonitor(f"http://127.0.0.1:{port}", "secret-st", str(sync_root)).check()
        assert st.online is True
        assert st.connected_peers == 1 and st.total_peers == 2
        assert st.folder_id == "wx-vault"
        assert st.completion_pct == pytest.approx(90.0)
        assert len(st.conflicts) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_manual_keys_cold_backup_and_autostart_cmd(tmp_path):
    priv = tmp_path / "priv"
    sync = tmp_path / "vault"
    (sync / "_wechat_events" / "devices" / "PC-A" / "2026-11").mkdir(parents=True)
    (sync / "_wechat_events" / "devices" / "PC-A" / "2026-11" / "seg_1_001.jsonl").write_text("{}\n", encoding="utf-8")
    (sync / "微信聊天" / "_media" / "image").mkdir(parents=True)
    (sync / "微信聊天" / "_media" / "image" / "abc.png").write_bytes(b"pngdata")
    (sync / "微信聊天" / "私聊" / "张三").mkdir(parents=True)
    (sync / "微信聊天" / "私聊" / "张三" / "2026-11.md").write_text("# skip me", encoding="utf-8")
    (sync / ".stignore").write_text("微信聊天/*.md\n", encoding="utf-8")

    priv.mkdir()
    kf = str(priv / "wx4_keys.json")
    ikf = str(priv / "wx4_img_key.txt")
    cnt = import_manual_keys_json(
        json.dumps({"message/message_0.db": {"enc_key": "00" * 32, "salt": "11" * 16}}),
        "",
        kf,
    )
    assert cnt == 1
    import_manual_img_key("0123456789abcdef", ikf)
    diag = get_key_diagnostics("", kf, ikf)
    assert diag["has_img_key"] is True

    # Portable dir with a local_bootstrap.json that MUST be excluded from backup
    port_dir = tmp_path / "portable"
    (port_dir / "src").mkdir(parents=True)
    (port_dir / "src" / "main.py").write_text("print(1)", encoding="utf-8")
    (port_dir / "local_bootstrap.json").write_text("{}", encoding="utf-8")

    bak_target = tmp_path / "usb"
    res = create_cold_backup(str(sync), str(bak_target), portable_dir=str(port_dir))
    bak_dir = res["backup_dir"]
    assert res["mode"] == "incremental"
    assert res["files_skipped"] == 0
    assert os.path.basename(bak_dir) == "WxMemVault_Backup"
    assert os.path.isfile(os.path.join(bak_dir, "backup_manifest.json"))
    assert os.path.isfile(os.path.join(bak_dir, "WxMemVault", "_wechat_events", "devices", "PC-A", "2026-11", "seg_1_001.jsonl"))
    assert os.path.isfile(os.path.join(bak_dir, "WxMemVault", "微信聊天", "_media", "image", "abc.png"))
    assert not os.path.exists(os.path.join(bak_dir, "WxMemVault", "微信聊天", "私聊"))
    assert os.path.isfile(os.path.join(bak_dir, "WxMemSync_Portable", "src", "main.py"))
    assert not os.path.exists(os.path.join(bak_dir, "WxMemSync_Portable", "local_bootstrap.json"))

    # Second run after adding 1 segment + 1 image copies ONLY the 2 new files and skips unchanged ones
    (sync / "_wechat_events" / "devices" / "PC-A" / "2026-11" / "seg_1_002.jsonl").write_text('{"id":2}\n', encoding="utf-8")
    (sync / "微信聊天" / "_media" / "image" / "def.png").write_bytes(b"newpng")
    res2 = create_cold_backup(str(sync), str(bak_target), portable_dir=str(port_dir))
    assert res2["backup_dir"] == bak_dir
    assert res2["mode"] == "incremental"
    assert res2["files_copied"] == 2
    assert res2["files_skipped"] >= 4
    assert os.path.isfile(os.path.join(bak_dir, "WxMemVault", "_wechat_events", "devices", "PC-A", "2026-11", "seg_1_001.jsonl"))
    assert os.path.isfile(os.path.join(bak_dir, "WxMemVault", "_wechat_events", "devices", "PC-A", "2026-11", "seg_1_002.jsonl"))
    assert os.path.isfile(os.path.join(bak_dir, "WxMemVault", "微信聊天", "_media", "image", "def.png"))
    manifest = json.loads(open(os.path.join(bak_dir, "backup_manifest.json"), encoding="utf-8").read())
    assert manifest["mode"] == "incremental"
    assert manifest["files_copied"] == 2

    # Selecting WxMemVault_Backup directly does not nest WxMemVault_Backup/WxMemVault_Backup
    res3 = create_cold_backup(str(sync), bak_dir, portable_dir=str(port_dir))
    assert res3["backup_dir"] == bak_dir
    assert res3["files_copied"] == 0

    cmd = build_autostart_command(
        str(tmp_path / "local_bootstrap.json"),
        pythonw_exe=r"C:\py\python.exe",
        portable_dir=str(port_dir),
    )
    assert "wxmemsync.service.tray" in cmd
    assert "--silent" in cmd
    assert "--portable-dir" in cmd


def test_web_console_csrf_rules_orphans_and_scheduler(tmp_path, monkeypatch):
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
    media_img = sync / "微信聊天" / "_media" / "image"
    media_img.mkdir(parents=True)
    (media_img / "orphan123.png").write_bytes(b"x" * 2048)

    with ArchiveDB(os.path.join(acc_priv, "archive.db")) as db:
        db.ingest_events(
            [
                {
                    "v": 2, "ev": "session_meta", "device_id": cfg.device_id,
                    "session_wxid": "grp1@chatroom", "display_name": "测试群",
                    "proposed_stable_dir": "测试群", "is_group": 1, "observed_at": 1000,
                },
                {
                    "v": 2, "ev": "msg", "device_id": cfg.device_id,
                    "session_wxid": "grp1@chatroom", "msg_uid": "svr:1", "server_id": 1,
                    "create_time": 1795852800, "msg_type": 1, "kind": "text", "text": "hello",
                },
            ],
            rules,
            owner,
        )

    # Mock find_account & find_weixin_processes to verify offline/online summary text
    monkeypatch.setattr("wxmemsync.wx4.paths.find_account", lambda wxid=None: None)
    monkeypatch.setattr("wxmemsync.core.pipeline.wx4_paths.find_account", lambda wxid=None: None)
    monkeypatch.setattr("wxmemsync.service.scheduler.wx4_key.find_weixin_processes", lambda: [])

    sched = SyncScheduler(str(boot))
    snap = sched.run_once_blocking()
    assert snap.color == "green"
    assert "微信未运行" in snap.summary
    assert snap.syncing is False

    monkeypatch.setattr("wxmemsync.service.scheduler.wx4_key.find_weixin_processes", lambda: [{"pid": 1234}])
    snap_on = sched.run_once_blocking()
    assert snap_on.color == "green"
    assert "微信未运行" not in snap_on.summary

    # Test tray icon generation for all 4 colors
    for c in ("green", "blue", "yellow", "red"):
        im = create_tray_image(c)
        assert im.size == (64, 64)

    console = LocalWebConsole(str(boot), scheduler=sched)
    url = console.start()
    base = url.split("/?")[0]
    try:
        # GET /api/state
        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.loads(r.read().decode("utf-8"))
            assert st["owner_wxid"] == owner
            assert len(st["sessions"]) == 1

        # POST without CSRF must be rejected 403
        req_bad = urllib.request.Request(
            f"{base}/api/stignore/fix",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-CSRF-Token": "wrong"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_bad)
        assert exc.value.code == 403

        def post(path, payload):
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": console.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read().decode("utf-8"))

        assert post("/api/stignore/fix", {})["ok"] is True
        assert post("/api/rules/session", {"session_wxid": "grp1@chatroom", "tier": "primary"})["ok"] is True
        loaded_rules = SharedRules.load_or_init(cfg.events_root())
        assert "grp1@chatroom" in loaded_rules.starred_groups

        scan_res = post("/api/orphans/scan", {})
        assert scan_res["count"] == 1
        clean_res = post("/api/orphans/clean", {})
        assert clean_res["deleted_files"] == 1
        assert not (media_img / "orphan123.png").exists()

        # Non-loopback Syncthing URL rejected by /api/config
        with pytest.raises(urllib.error.HTTPError) as exc2:
            post("/api/config", {"syncthing_url": "http://10.0.0.5:8384"})
        assert exc2.value.code == 400
    finally:
        console.stop()
        sched.stop()


def test_web_ui_css_pagination_reconcile_and_ignore_list(tmp_path, monkeypatch):
    """Regression: visible tab text, >100 sessions, immediate DB reconcile, ignore protections."""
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
    evs = []
    for i in range(150):
        sw = f"g{i:03d}@chatroom"
        evs.append({
            "v": 2, "ev": "session_meta", "device_id": cfg.device_id,
            "session_wxid": sw, "display_name": f"群{i:03d}<&'>",
            "proposed_stable_dir": f"群{i:03d}", "is_group": 1, "observed_at": 1000 + i,
        })
        evs.append({
            "v": 2, "ev": "msg", "device_id": cfg.device_id,
            "session_wxid": sw, "msg_uid": f"svr:{i+1}", "server_id": i + 1,
            "create_time": 1795852800 + i, "msg_type": 1, "kind": "text", "text": "msg",
        })
    with ArchiveDB(os.path.join(acc_priv, "archive.db")) as db:
        db.ingest_events(evs, rules, owner)

    monkeypatch.setattr("wxmemsync.wx4.paths.find_account", lambda wxid=None: None)
    console = LocalWebConsole(str(boot))
    url = console.start()
    base = url.split("/?")[0]
    try:
        with urllib.request.urlopen(f"{base}/") as r:
            html = r.read().decode("utf-8")
            assert "color:var(--text)" in html
            assert "justify-self:start" in html
            assert "escHtml" in html

        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.loads(r.read().decode("utf-8"))
            assert len(st["sessions"]) == 150

        def post(path, payload):
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": console.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read().decode("utf-8"))

        # Tier change immediately reconciles into archive.db without waiting for scheduler
        post("/api/rules/session", {"session_wxid": "g000@chatroom", "tier": "primary"})
        with urllib.request.urlopen(f"{base}/api/state") as r:
            st2 = json.loads(r.read().decode("utf-8"))
            g0 = next(s for s in st2["sessions"] if s["session_wxid"] == "g000@chatroom")
            assert g0["tier"] == "primary"

        # Ignore & unignore works, filehelper is protected
        post("/api/rules/session", {"session_wxid": "wxid_spam", "action": "ignore"})
        assert "wxid_spam" in SharedRules.load_or_init(cfg.events_root()).ignore_list
        post("/api/rules/session", {"session_wxid": "wxid_spam", "action": "unignore"})
        assert "wxid_spam" not in SharedRules.load_or_init(cfg.events_root()).ignore_list

        with pytest.raises(urllib.error.HTTPError) as exc:
            post("/api/rules/session", {"session_wxid": "filehelper", "action": "ignore"})
        assert exc.value.code == 400
    finally:
        console.stop()


def test_syncthing_config_xml_autodiscovery(tmp_path):
    homes = _extract_syncthing_homes_from_cmdline(
        r'"C:\Tools\Syncthing\syncthing.exe" -H "C:\Tools\Syncthing\config" --no-browser'
    )
    assert homes == [r"C:\Tools\Syncthing\config"]

    xml_p = tmp_path / "config.xml"
    xml_p.write_text(
        '<configuration version="37">'
        '<gui enabled="true" tls="false">'
        '<address>0.0.0.0:8384</address>'
        '<apikey>test-api-key-123</apikey>'
        '</gui></configuration>',
        encoding="utf-8",
    )
    found = discover_local_syncthing_config([str(xml_p)])
    assert found is not None
    assert found["url"] == "http://127.0.0.1:8384"
    assert found["api_key"] == "test-api-key-123"


def test_web_ui_batch_rules_search_and_mcp_config(tmp_path, monkeypatch):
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
                {"v": 2, "ev": "session_meta", "device_id": cfg.device_id, "session_wxid": "g1@chatroom", "display_name": "群一", "proposed_stable_dir": "群一", "is_group": 1, "observed_at": 1000},
                {"v": 2, "ev": "session_meta", "device_id": cfg.device_id, "session_wxid": "g2@chatroom", "display_name": "群二", "proposed_stable_dir": "群二", "is_group": 1, "observed_at": 1001},
                {"v": 2, "ev": "msg", "device_id": cfg.device_id, "session_wxid": "g1@chatroom", "msg_uid": "svr:1", "server_id": 1, "create_time": 1795852800, "msg_type": 1, "kind": "text", "text": "核心密码备忘"},
                {"v": 2, "ev": "msg", "device_id": cfg.device_id, "session_wxid": "g2@chatroom", "msg_uid": "svr:2", "server_id": 2, "create_time": 1795852810, "msg_type": 1, "kind": "text", "text": "项目排期"},
            ],
            rules,
            owner,
        )

    monkeypatch.setattr("wxmemsync.wx4.paths.find_account", lambda wxid=None: None)
    console = LocalWebConsole(str(boot))
    url = console.start()
    base = url.split("/?")[0]
    try:
        with urllib.request.urlopen(f"{base}/") as r:
            html = r.read().decode("utf-8")
            assert "选择目录…" in html
            assert "5. AI 接入与记忆试搜" in html
            assert "autoDiscoverSyncthing" in html

        with urllib.request.urlopen(f"{base}/api/state") as r:
            st = json.loads(r.read().decode("utf-8"))
            mcp_obj = json.loads(st["mcp_config_json"])
            assert "wxmemsync" in mcp_obj["mcpServers"]

        def post(path, payload):
            req = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-CSRF-Token": console.csrf_token},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read().decode("utf-8"))

        # Batch promote two groups to primary -> immediately searchable via /api/search
        res_b = post("/api/rules/batch", {"session_wxids": ["g1@chatroom", "g2@chatroom"], "tier": "primary"})
        assert res_b["updated"] == 2

        res_s = post("/api/search", {"query": "密码", "tier": "primary"})
        assert res_s["count"] == 1
        assert "elapsed_ms" in res_s
    finally:
        console.stop()
