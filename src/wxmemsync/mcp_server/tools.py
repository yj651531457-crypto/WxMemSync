# -*- coding: utf-8 -*-
"""Shared AI retrieval & diagnostic tool implementations with token-budget guards."""
from __future__ import annotations

from datetime import datetime
import os
import time

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import BootstrapConfig, VaultMeta
from wxmemsync.service.key_helper import get_key_diagnostics
from wxmemsync.service.secrets import LocalSecrets
from wxmemsync.service.syncthing import SyncthingMonitor
from wxmemsync.wx4 import paths as wx4_paths

MAX_TEXT_PREVIEW = 500
MAX_TIMELINE_TEXT = 800


def _parse_date_bound(val: str | int | None, is_end: bool = False) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, int):
        return val
    s = str(val).strip()
    if s.isdigit():
        return int(s)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d" and is_end:
                dt = dt.replace(hour=23, minute=59, second=59)
            return int(dt.timestamp())
        except ValueError:
            continue
    raise ValueError(f"无法解析日期格式: {val!r}（请使用 YYYY-MM-DD）")


def _fmt_ts(ts: int) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    s = (text or "").strip()
    if len(s) <= limit:
        return s, False
    return s[:limit] + "...(已截断，可调用 get_file_record 或 get_message_context 查看)", True


def _resolve_context(bootstrap_path: str) -> tuple[BootstrapConfig, str, str]:
    cfg = BootstrapConfig.load_or_init(bootstrap_path)
    meta = VaultMeta.load(cfg.events_root())
    acc = None
    try:
        acc = wx4_paths.find_account()
    except Exception:
        acc = None
    owner_wxid = meta.owner_wxid if meta else (acc or {}).get("wxid", "")
    if not owner_wxid:
        raise RuntimeError("尚未初始化绑定账号，请先运行一次同步")
    db_path = os.path.join(cfg.private_account_dir(owner_wxid), "archive.db")
    if not os.path.isfile(db_path):
        raise RuntimeError(f"未找到记忆库文件: {db_path}")
    return cfg, owner_wxid, db_path


def _format_msg_item(m: dict, text_limit: int = MAX_TEXT_PREVIEW) -> dict:
    preview, truncated = _truncate(m.get("text") or "", text_limit)
    out = {
        "id": m["id"],
        "msg_uid": m["msg_uid"],
        "session_wxid": m["session_wxid"],
        "time": _fmt_ts(m["create_time"]),
        "sender": "我" if m.get("is_sender") else (m.get("canonical_sender_name") or m.get("sender_name") or "系统"),
        "kind": m["kind"],
        "is_recalled": bool(m.get("is_recalled")),
        "text": preview,
        "truncated": truncated,
    }
    if m.get("session_display"):
        out["session_display"] = m["session_display"]
    if m.get("file_name"):
        out["file_name"] = m["file_name"]
    if m.get("file_local_path"):
        out["file_local_path"] = m["file_local_path"]
    if m.get("file_content"):
        fc_prev, fc_trunc = _truncate(m["file_content"], 300)
        out["file_content_preview"] = fc_prev
        out["file_content_truncated"] = fc_trunc
    return out


class MemoryToolkit:
    """Implements the 6 MCP/CLI read-only tools backed by ArchiveDB."""

    def __init__(self, bootstrap_path: str):
        self.bootstrap_path = bootstrap_path

    def list_sessions(
        self,
        query: str | None = None,
        tier: str = "primary",
        limit: int = 20,
    ) -> dict:
        cfg, _owner, db_path = _resolve_context(self.bootstrap_path)
        capped = min(max(int(limit or 20), 1), 100)
        with ArchiveDB(db_path) as db:
            rows = db.list_sessions(query=query, tier=tier, limit=capped)
        items = []
        for r in rows:
            sub = "重要群聊" if (r["tier"] == "primary" and r["is_group"]) else (
                "私聊" if r["tier"] == "primary" else "其他群聊"
            )
            items.append(
                {
                    "session_wxid": r["session_wxid"],
                    "display_name": r["display_name"],
                    "tier": r["tier"],
                    "is_group": bool(r["is_group"]),
                    "msg_count": r["msg_count"],
                    "last_msg_time": _fmt_ts(r["last_msg_time"]),
                    "md_dir": os.path.join(cfg.md_output_root, sub, r["stable_dir"])
                    if r["tier"] != "hidden"
                    else "",
                }
            )
        return {"count": len(items), "tier": tier, "sessions": items}

    def search_messages(
        self,
        query: str,
        session_wxid: str | None = None,
        tier: str = "primary",
        start_date: str | int | None = None,
        end_date: str | int | None = None,
        sender: str | None = None,
        only_files: bool = False,
        limit: int = 20,
    ) -> dict:
        _cfg, _owner, db_path = _resolve_context(self.bootstrap_path)
        st_ts = _parse_date_bound(start_date, is_end=False)
        et_ts = _parse_date_bound(end_date, is_end=True)
        with ArchiveDB(db_path) as db:
            rows = db.search_messages(
                query=query,
                session_wxid=session_wxid,
                tier=tier,
                start_time=st_ts,
                end_time=et_ts,
                sender=sender,
                only_files=only_files,
                limit=limit,
            )
        return {
            "query": query,
            "tier": tier,
            "count": len(rows),
            "results": [_format_msg_item(r, MAX_TEXT_PREVIEW) for r in rows],
        }

    def get_message_context(
        self,
        session_wxid: str,
        anchor_id: int,
        before: int = 10,
        after: int = 10,
    ) -> dict:
        _cfg, _owner, db_path = _resolve_context(self.bootstrap_path)
        with ArchiveDB(db_path) as db:
            sess = db.get_session(session_wxid)
            rows = db.get_message_context(
                session_wxid=session_wxid,
                anchor_id=int(anchor_id),
                before=min(max(int(before), 0), 50),
                after=min(max(int(after), 0), 50),
            )
        return {
            "session_wxid": session_wxid,
            "display_name": sess["display_name"] if sess else session_wxid,
            "anchor_id": int(anchor_id),
            "count": len(rows),
            "messages": [_format_msg_item(r, MAX_TIMELINE_TEXT) for r in rows],
        }

    def get_session_timeline(
        self,
        session_wxid: str,
        start_date: str | int | None = None,
        end_date: str | int | None = None,
        limit: int = 100,
        cursor: int = 0,
    ) -> dict:
        _cfg, _owner, db_path = _resolve_context(self.bootstrap_path)
        st_ts = _parse_date_bound(start_date, is_end=False)
        et_ts = _parse_date_bound(end_date, is_end=True)
        lim = min(max(int(limit or 100), 1), 200)
        off = max(int(cursor or 0), 0)
        with ArchiveDB(db_path) as db:
            sess = db.get_session(session_wxid)
            rows = db.get_session_timeline(
                session_wxid=session_wxid,
                start_time=st_ts,
                end_time=et_ts,
                limit=lim,
                offset=off,
            )
        return {
            "session_wxid": session_wxid,
            "display_name": sess["display_name"] if sess else session_wxid,
            "count": len(rows),
            "next_cursor": off + len(rows) if len(rows) == lim else None,
            "messages": [_format_msg_item(r, MAX_TIMELINE_TEXT) for r in rows],
        }

    def get_file_record(self, session_wxid: str, msg_uid: str) -> dict:
        _cfg, _owner, db_path = _resolve_context(self.bootstrap_path)
        with ArchiveDB(db_path) as db:
            rec = db.get_file_record(session_wxid, msg_uid)
        if not rec:
            raise ValueError(f"未找到文件消息记录: {session_wxid} / {msg_uid}")
        return {
            "id": rec["id"],
            "session_wxid": rec["session_wxid"],
            "msg_uid": rec["msg_uid"],
            "time": _fmt_ts(rec["create_time"]),
            "sender": "我" if rec.get("is_sender") else (rec.get("canonical_sender_name") or rec.get("sender_name")),
            "source_device": rec.get("source_device") or "",
            "file_name": rec.get("file_name") or "",
            "file_local_path": rec.get("file_local_path") or "",
            "file_local_exists": bool(rec.get("file_local_path") and os.path.isfile(rec["file_local_path"])),
            "file_content": rec.get("file_content"),
            "text": rec.get("text") or "",
        }

    def get_sync_status(self) -> dict:
        cfg, owner_wxid, db_path = _resolve_context(self.bootstrap_path)
        priv_dir = cfg.private_account_dir(owner_wxid)
        with ArchiveDB(db_path) as db:
            stats = db.get_stats()

        acc = None
        try:
            acc = wx4_paths.find_account(owner_wxid)
        except Exception:
            acc = None
        key_diag = get_key_diagnostics(
            (acc or {}).get("db_storage", ""),
            os.path.join(priv_dir, "wx4_keys.json"),
            os.path.join(priv_dir, "wx4_img_key.txt"),
        )

        st_dict = {}
        try:
            api_key = LocalSecrets.load(priv_dir).syncthing_api_key
            st = SyncthingMonitor(cfg.syncthing_url, api_key, cfg.sync_root).check()
            st_dict = {
                "configured": st.configured,
                "online": st.online,
                "completion_pct": st.completion_pct,
                "conflicts": len(st.conflicts),
                "error": st.error,
            }
        except Exception as exc:
            st_dict = {"error": str(exc)}

        devices = {}
        dev_root = os.path.join(cfg.events_root(), "devices")
        if os.path.isdir(dev_root):
            for dev in sorted(os.listdir(dev_root)):
                dp = os.path.join(dev_root, dev)
                if not os.path.isdir(dp):
                    continue
                cnt = 0
                latest = 0
                for r, _d, fs in os.walk(dp):
                    for fn in fs:
                        if fn.endswith(".jsonl"):
                            cnt += 1
                            try:
                                latest = max(latest, int(os.path.getmtime(os.path.join(r, fn))))
                            except OSError:
                                pass
                devices[dev] = {"segments": cnt, "last_event_time": _fmt_ts(latest)}

        return {
            "owner_wxid": owner_wxid,
            "device_id": cfg.device_id,
            "stats": stats,
            "key_diagnostics": key_diag,
            "syncthing": st_dict,
            "devices": devices,
            "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }


TOOL_SCHEMAS = [
    {
        "name": "list_sessions",
        "description": "列出微信会话（默认仅主记忆区：私聊、星标重要群、文件传输助手）。可按名称搜索，返回 wxid、消息数与对应 Obsidian 目录。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "可选，按会话名或 wxid 模糊过滤"},
                "tier": {"type": "string", "enum": ["primary", "archive", "hidden", "all"], "default": "primary"},
                "limit": {"type": "integer", "default": 20, "maximum": 100},
            },
        },
    },
    {
        "name": "search_messages",
        "description": "检索微信聊天记忆（含正文、文件名及<=64KB小文本/配置文件内容）。默认仅检索主记忆区(primary)，支持任意中文短词。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词（支持 1-2 字中文短词及完整词组）"},
                "session_wxid": {"type": "string", "description": "可选，限定单个会话"},
                "tier": {"type": "string", "enum": ["primary", "archive", "hidden", "all"], "default": "primary"},
                "start_date": {"type": "string", "description": "可选，起始日期 YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "可选，结束日期 YYYY-MM-DD"},
                "sender": {"type": "string", "description": "可选，按发送者备注/昵称过滤"},
                "only_files": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 20, "maximum": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_message_context",
        "description": "以搜索命中的消息 id 为锚点，获取同一会话前后若干条连续对话以还原完整上下文。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_wxid": {"type": "string"},
                "anchor_id": {"type": "integer"},
                "before": {"type": "integer", "default": 10, "maximum": 50},
                "after": {"type": "integer", "default": 10, "maximum": 50},
            },
            "required": ["session_wxid", "anchor_id"],
        },
    },
    {
        "name": "get_session_timeline",
        "description": "按时间正序分页读取某会话在指定日期区间的对话流。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_wxid": {"type": "string"},
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "limit": {"type": "integer", "default": 100, "maximum": 200},
                "cursor": {"type": "integer", "default": 0},
            },
            "required": ["session_wxid"],
        },
    },
    {
        "name": "get_file_record",
        "description": "获取某条文件消息的完整本地路径与已抽取的小型文本/配置文件正文（适合查询密码、密钥、配置）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_wxid": {"type": "string"},
                "msg_uid": {"type": "string"},
            },
            "required": ["session_wxid", "msg_uid"],
        },
    },
    {
        "name": "get_sync_status",
        "description": "获取 WxMemSync 当前同步健康状态、总会话/消息数、密钥覆盖率、各设备分段统计与 Syncthing 状态。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]
