# -*- coding: utf-8 -*-
"""Unified CLI entrypoint for WxMemSync."""
from __future__ import annotations

import argparse
import io
import json
import os
import sys

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import BootstrapConfig, VaultMeta
from wxmemsync.core.pipeline import SyncEngine
from wxmemsync.service.cold_backup import create_cold_backup
from wxmemsync.service.key_helper import launch_elevated_key_refresh
from wxmemsync.service.tray import WxMemSyncTrayApp
from wxmemsync.service.web_ui import LocalWebConsole

from .server import MCPStdioServer
from .tools import MemoryToolkit


def _ensure_utf8_console() -> None:
    if sys.platform == "win32":
        for name in ("stdout", "stderr"):
            stream = getattr(sys, name, None)
            if stream is not None and hasattr(stream, "buffer"):
                try:
                    setattr(
                        sys,
                        name,
                        io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
                    )
                except Exception:
                    pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_console()
    ap = argparse.ArgumentParser(prog="wxmemsync", description="WxMemSync CLI")
    ap.add_argument(
        "--bootstrap",
        default=os.environ.get("WXMEM_BOOTSTRAP") or os.path.join(os.getcwd(), "local_bootstrap.json"),
        help="Path to local_bootstrap.json",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Run one incremental sync cycle")
    p_sync.add_argument("--init", action="store_true")
    p_sync.add_argument("--wxid", default="")

    p_rk = sub.add_parser("refresh-key", help="Launch elevated UAC WeChat key refresh")
    p_rk.add_argument("--wxid", default="")

    p_sess = sub.add_parser("sessions", help="List sessions")
    p_sess.add_argument("--query", default=None)
    p_sess.add_argument("--tier", default="primary", choices=["primary", "archive", "hidden", "all"])
    p_sess.add_argument("--limit", type=int, default=20)

    p_search = sub.add_parser("search", help="Search chat memory")
    p_search.add_argument("query")
    p_search.add_argument("--session", default=None)
    p_search.add_argument("--tier", default="primary", choices=["primary", "archive", "hidden", "all"])
    p_search.add_argument("--start-date", default=None)
    p_search.add_argument("--end-date", default=None)
    p_search.add_argument("--sender", default=None)
    p_search.add_argument("--only-files", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)

    p_ctx = sub.add_parser("context", help="Get message context window")
    p_ctx.add_argument("session_wxid")
    p_ctx.add_argument("anchor_id", type=int)
    p_ctx.add_argument("--before", type=int, default=10)
    p_ctx.add_argument("--after", type=int, default=10)

    p_tl = sub.add_parser("timeline", help="Get session timeline")
    p_tl.add_argument("session_wxid")
    p_tl.add_argument("--start-date", default=None)
    p_tl.add_argument("--end-date", default=None)
    p_tl.add_argument("--limit", type=int, default=100)
    p_tl.add_argument("--cursor", type=int, default=0)

    p_file = sub.add_parser("file", help="Get file message detail & content")
    p_file.add_argument("session_wxid")
    p_file.add_argument("msg_uid")

    sub.add_parser("status", help="Show sync diagnostics and stats")
    sub.add_parser("scan-orphans", help="Preview orphan media files")
    sub.add_parser("clean-orphans", help="Delete orphan media files")

    p_bak = sub.add_parser("backup", help="Create or update cold backup on removable drive")
    p_bak.add_argument("target_dir")
    p_bak.add_argument("--portable-dir", default="")
    p_bak.add_argument("--full", action="store_true", help="Create a full timestamped snapshot instead of incremental backup")

    sub.add_parser("web", help="Run standalone local Web console until Ctrl+C")
    p_tray = sub.add_parser("tray", help="Run Windows system tray daemon")
    p_tray.add_argument("--init", action="store_true")
    p_tray.add_argument("--portable-dir", default="")
    sub.add_parser("mcp", help="Run stdio MCP Server")

    args = ap.parse_args(argv)
    tk = MemoryToolkit(args.bootstrap)

    if args.cmd == "sync":
        res = SyncEngine(args.bootstrap, init_if_empty=args.init, wxid_override=args.wxid).run_cycle()
        print(json.dumps(res.__dict__, ensure_ascii=False, indent=2))
        return 0 if res.ok or res.status in ("key_needed", "degraded") else 2
    if args.cmd == "refresh-key":
        ok = launch_elevated_key_refresh(args.bootstrap, args.wxid)
        print(json.dumps({"launched": ok}, ensure_ascii=False))
        return 0 if ok else 1
    if args.cmd == "sessions":
        print(json.dumps(tk.list_sessions(args.query, args.tier, args.limit), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "search":
        print(
            json.dumps(
                tk.search_messages(
                    args.query,
                    session_wxid=args.session,
                    tier=args.tier,
                    start_date=args.start_date,
                    end_date=args.end_date,
                    sender=args.sender,
                    only_files=args.only_files,
                    limit=args.limit,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.cmd == "context":
        print(json.dumps(tk.get_message_context(args.session_wxid, args.anchor_id, args.before, args.after), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "timeline":
        print(json.dumps(tk.get_session_timeline(args.session_wxid, args.start_date, args.end_date, args.limit, args.cursor), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "file":
        print(json.dumps(tk.get_file_record(args.session_wxid, args.msg_uid), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "status":
        print(json.dumps(tk.get_sync_status(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd in ("scan-orphans", "clean-orphans"):
        cfg = BootstrapConfig.load_or_init(args.bootstrap)
        meta = VaultMeta.load(cfg.events_root())
        if not meta:
            raise RuntimeError("尚未初始化绑定账号")
        db_p = os.path.join(cfg.private_account_dir(meta.owner_wxid), "archive.db")
        with ArchiveDB(db_p) as db:
            if args.cmd == "scan-orphans":
                orphans = db.scan_orphan_media(cfg.media_root())
                print(json.dumps({"count": len(orphans), "total_bytes": sum(o["bytes"] for o in orphans)}, ensure_ascii=False))
            else:
                print(json.dumps(db.clean_orphan_media(cfg.media_root()), ensure_ascii=False))
        return 0
    if args.cmd == "backup":
        cfg = BootstrapConfig.load_or_init(args.bootstrap)
        print(
            json.dumps(
                create_cold_backup(
                    cfg.sync_root,
                    args.target_dir,
                    args.portable_dir or None,
                    full_snapshot=args.full,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if args.cmd == "web":
        c = LocalWebConsole(args.bootstrap)
        url = c.start()
        print(f"Web Console running at: {url}")
        try:
            import time
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            c.stop()
        return 0
    if args.cmd == "tray":
        return WxMemSyncTrayApp(args.bootstrap, init_if_empty=args.init, portable_dir=args.portable_dir or None).run()
    if args.cmd == "mcp":
        return MCPStdioServer(args.bootstrap).serve()
    return 1


if __name__ == "__main__":
    sys.exit(main())
