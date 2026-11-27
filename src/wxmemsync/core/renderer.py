# -*- coding: utf-8 -*-
"""Deterministic monthly Obsidian Markdown renderer with 30-min sectioning and READONLY lock."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import time

from .archive_db import ArchiveDB
from .utils import atomic_write_text, clear_readonly

SILENCE_SPLIT_SECONDS = 1800  # 30 minutes
READONLY_BANNER = "> 本文件由 WxMemSync 自动生成并设为只读保护，请勿直接修改正文；批注请在个人笔记中使用双链引用。"


def _tier_subdir(tier: str, is_group: bool) -> str | None:
    if tier == "hidden":
        return None
    if tier == "primary":
        return "重要群聊" if is_group else "私聊"
    return "其他群聊"


def _format_sender(m: dict) -> str:
    if m.get("is_sender"):
        return "我"
    canon = (m.get("canonical_sender_name") or "").strip()
    nick = (m.get("sender_name") or "").strip()
    if canon and nick and canon != nick:
        return f"{canon} ({nick})"
    return canon or nick or "系统"


def _render_month_markdown(
    sess: dict,
    month_key: str,
    msgs: list[dict],
    media_rel_map: dict[str, str],
) -> str:
    display = sess["display_name"]
    tier = sess["tier"]
    is_group = bool(sess["is_group"])
    tag = "微信聊天/重要群聊" if (tier == "primary" and is_group) else (
        "微信聊天/其他群聊" if is_group else "微信聊天/私聊"
    )
    times = [int(m["create_time"]) for m in msgs if m.get("create_time")]
    d_start = datetime.fromtimestamp(min(times)).strftime("%Y-%m-%d") if times else "?"
    d_end = datetime.fromtimestamp(max(times)).strftime("%Y-%m-%d") if times else "?"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    lines = [
        "---",
        f'title: "{display.replace(chr(34), chr(39))} ({month_key})"',
        "type: wechat-chat",
        f"tier: {tier}",
        f"tags: [{tag}]",
        f"wxid: {sess['session_wxid']}",
        f'month: "{month_key}"',
        f"message_count: {len(msgs)}",
        f'date_range: "{d_start} -> {d_end}"',
        f'synced_at: "{now_str}"',
        "---",
        "",
        f"# {display} ({month_key})",
        "",
        READONLY_BANNER,
        "",
    ]

    last_date = ""
    last_ts = 0
    for m in msgs:
        ts = int(m.get("create_time") or 0)
        dt = datetime.fromtimestamp(ts) if ts else None
        date_str = dt.strftime("%Y-%m-%d") if dt else "未知日期"
        hhmm = dt.strftime("%H:%M") if dt else "??:??"
        hhmmss = dt.strftime("%H:%M:%S") if dt else "??:??:??"

        if date_str != last_date:
            lines.append(f"### {date_str}")
            lines.append("")
            lines.append(f"#### {hhmm}")
            lines.append("")
            last_date = date_str
            last_ts = ts
        elif ts and last_ts and (ts - last_ts) > SILENCE_SPLIT_SECONDS:
            lines.append(f"#### {hhmm}")
            lines.append("")
        if ts:
            last_ts = ts

        who = _format_sender(m)
        recall_tag = " [已撤回]" if m.get("is_recalled") else ""
        lines.append(f"**{hhmmss} {who}{recall_tag}**")

        body = (m.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not body:
            body = f"[{m.get('kind') or '消息'}]"
        for bl in body.split("\n"):
            lines.append("> " + bl if bl else ">")

        if m.get("file_local_path"):
            lines.append(f"> 本地文件: `{m['file_local_path']}`")

        if m.get("file_content") is not None:
            fname = m.get("file_name") or "file"
            ext = os.path.splitext(fname)[1].lstrip(".").lower() or "text"
            fc_body = m["file_content"].rstrip("\n")
            fence = "~~~~" if "```" in fc_body else "```"
            lines.append("")
            lines.append(f"{fence}{ext}")
            lines.append(fc_body)
            lines.append(fence)

        if tier == "primary" and m.get("msg_type") in (3, 43, 62):
            try:
                md5s = json.loads(m.get("media_md5s") or "[]")
            except ValueError:
                md5s = []
            embedded = False
            for md5 in md5s:
                rel = media_rel_map.get(md5)
                if rel:
                    lines.append(f"![[{rel}]]")
                    embedded = True
                    break
            if not embedded and m.get("msg_type") == 3 and md5s:
                lines.append("> [图片待补解]")

        if m.get("transcript"):
            lines.append(f"> [语音转写] {m['transcript']}")
        if m.get("ocr_text"):
            lines.append(f"> [OCR] {m['ocr_text']}")

        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _content_digest(sess: dict, msgs: list[dict], media_rel_map: dict[str, str], rel_path: str) -> str:
    """Compute stable hash ignoring volatile synced_at timestamp."""
    h = hashlib.sha256()
    h.update(f"{rel_path}|{sess['display_name']}|{sess['tier']}".encode("utf-8"))
    for m in msgs:
        h.update(
            (
                f"{m['msg_uid']}|{m['is_recalled']}|{m['text']}|"
                f"{m['canonical_sender_name']}|{m['sender_name']}|"
                f"{m['file_local_path']}|{m.get('file_content') or ''}|"
                f"{m.get('transcript') or ''}|{m.get('ocr_text') or ''}"
            ).encode("utf-8")
        )
        if sess["tier"] == "primary" and m.get("msg_type") in (3, 43, 62):
            try:
                for md5 in json.loads(m.get("media_md5s") or "[]"):
                    if md5 in media_rel_map:
                        h.update(media_rel_map[md5].encode("utf-8"))
                        break
            except ValueError:
                pass
    return h.hexdigest()


class MarkdownRenderer:
    """Incrementally render monthly Obsidian notes and maintain _聊天索引.md."""

    def __init__(self, db: ArchiveDB, md_output_root: str, readonly: bool = True):
        self.db = db
        self.md_output_root = md_output_root
        self.readonly = readonly

    def _remove_old_file(self, rel_path: str) -> None:
        full = os.path.join(self.md_output_root, rel_path.replace("/", os.sep))
        if os.path.isfile(full):
            clear_readonly(full)
            try:
                os.remove(full)
            except OSError:
                pass
            # Clean empty parent directory if any
            parent = os.path.dirname(full)
            try:
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
            except OSError:
                pass

    def render(self, dirty_months: set[tuple[str, str]]) -> dict:
        os.makedirs(self.md_output_root, exist_ok=True)
        media_rel_map = self.db.get_media_rel_map()
        wrote = 0
        skipped = 0
        removed = 0
        now_ts = int(time.time())

        for swxid, month_key in sorted(dirty_months):
            sess = self.db.get_session(swxid)
            if not sess:
                continue
            old_state = self.db.conn.execute(
                "SELECT * FROM render_state WHERE session_wxid=? AND month_key=?",
                (swxid, month_key),
            ).fetchone()

            sub = _tier_subdir(sess["tier"], bool(sess["is_group"]))
            if sub is None:
                if old_state is not None:
                    self._remove_old_file(old_state["rel_path"])
                    with self.db.conn:
                        self.db.conn.execute(
                            "DELETE FROM render_state WHERE session_wxid=? AND month_key=?",
                            (swxid, month_key),
                        )
                    removed += 1
                continue

            msgs = self.db.get_month_messages(swxid, month_key)
            if not msgs:
                continue

            rel_path = f"{sub}/{sess['stable_dir']}/{month_key}.md"
            full_path = os.path.join(self.md_output_root, rel_path.replace("/", os.sep))
            digest = _content_digest(sess, msgs, media_rel_map, rel_path)

            if (
                old_state is not None
                and old_state["rel_path"] == rel_path
                and old_state["content_hash"] == digest
                and os.path.isfile(full_path)
            ):
                skipped += 1
                continue

            if old_state is not None and old_state["rel_path"] != rel_path:
                self._remove_old_file(old_state["rel_path"])

            content = _render_month_markdown(sess, month_key, msgs, media_rel_map)
            atomic_write_text(full_path, content, readonly=self.readonly)

            with self.db.conn:
                self.db.conn.execute(
                    "INSERT OR REPLACE INTO render_state("
                    "session_wxid, month_key, tier, rel_path, content_hash, msg_count, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (swxid, month_key, sess["tier"], rel_path, digest, len(msgs), now_ts),
                )
            wrote += 1

        if wrote > 0 or removed > 0 or not os.path.isfile(os.path.join(self.md_output_root, "_聊天索引.md")):
            self._render_index()

        return {"wrote": wrote, "skipped": skipped, "removed": removed}

    def _render_index(self) -> None:
        rows = self.db.conn.execute(
            "SELECT * FROM sessions WHERE msg_count > 0 AND tier != 'hidden' "
            "ORDER BY last_msg_time DESC"
        ).fetchall()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            "---",
            "title: 微信聊天索引",
            "type: wechat-index",
            f'synced_at: "{now_str}"',
            "---",
            "",
            "# 微信聊天索引",
            "",
            READONLY_BANNER,
            "",
            f"共 {len(rows)} 个活跃会话（按最近活跃排序）。",
            "",
        ]
        for tier_label, tier_key, grp_flag in (
            ("## 私聊（主记忆区）", "primary", 0),
            ("## 重要群聊（主记忆区）", "primary", 1),
            ("## 其他群聊（归档区）", "archive", 1),
        ):
            subset = [
                r for r in rows
                if r["tier"] == tier_key and int(r["is_group"]) == grp_flag
            ]
            if not subset:
                continue
            lines.append(tier_label)
            lines.append("")
            sub = _tier_subdir(tier_key, bool(grp_flag))
            for r in subset:
                months = self.db.session_months(r["session_wxid"])
                latest = months[-1] if months else ""
                link = f"{sub}/{r['stable_dir']}/{latest}" if latest else ""
                last_dt = (
                    datetime.fromtimestamp(int(r["last_msg_time"])).strftime("%Y-%m-%d")
                    if r["last_msg_time"]
                    else "-"
                )
                if link:
                    safe_label = str(r["display_name"]).replace("|", "｜").replace("]", "）")
                    lines.append(
                        f"- [[{link}|{safe_label}]] (`{r['msg_count']}` 条, 最近 `{last_dt}`, 共 {len(months)} 个月)"
                    )
                else:
                    lines.append(f"- {r['display_name']} (`{r['msg_count']}` 条)")
            lines.append("")

        idx_path = os.path.join(self.md_output_root, "_聊天索引.md")
        atomic_write_text(idx_path, "\n".join(lines).rstrip() + "\n", readonly=self.readonly)
