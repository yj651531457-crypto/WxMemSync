# -*- coding: utf-8 -*-
"""Incremental local_id watermark extractor, recall detector, and small-file reader."""
from __future__ import annotations

from datetime import datetime
import hashlib
import os
import re
import sqlite3
import time

from wxmemsync.wx4 import reader as wx4_reader

from .config import SharedRules
from .utils import build_msg_uid, safe_name

RE_MD5_BYTES = re.compile(rb"[0-9a-f]{32}")
RE_MD5_STR = re.compile(r"\b[0-9a-f]{32}\b")
RE_NEWMSGID = re.compile(r"<newmsgid>(\d+)</newmsgid>")
RECALL_PHRASES = ("撤回了一条消息", "recalled a message")


def _decode_small_text(raw: bytes) -> str | None:
    """Decode small text/config bytes; return None if binary."""
    if b"\x00" in raw[:4096]:
        return None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(enc)
            return text.replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return None


def _expand_recorditem(rec_xml_str: str, depth: int = 0, max_depth: int = 3) -> list[str]:
    """Recursively expand WeChat merged-forward <recordinfo> XML."""
    if not rec_xml_str or depth > max_depth:
        return []
    inner = wx4_reader._xml(rec_xml_str)
    if inner is None:
        return []
    indent = "  " * depth
    lines: list[str] = []
    for item in inner.findall(".//dataitem"):
        sname = (wx4_reader._txt(item, "sourcename") or "").strip()
        stime = (wx4_reader._txt(item, "sourcetime") or "").strip()
        dtype = (wx4_reader._txt(item, "datatype") or "").strip()
        desc = (wx4_reader._txt(item, "datadesc") or wx4_reader._txt(item, "datatitle") or "").strip()
        head = " ".join(p for p in (stime, sname) if p) or "消息"
        if dtype == "17":
            sub_rec = wx4_reader._find(item, "recordxml")
            lines.append(f"{indent}- [{head}] [合并转发]")
            if sub_rec is not None:
                import xml.etree.ElementTree as ET
                sub_str = ET.tostring(sub_rec, encoding="unicode")
                lines.extend(_expand_recorditem(sub_str, depth + 1, max_depth))
        else:
            body = desc.replace("\r\n", "\n").replace("\r", "\n")
            if "\n" in body:
                first_l, *rest_l = body.split("\n")
                lines.append(f"{indent}- [{head}] {first_l}")
                for rl in rest_l:
                    lines.append(f"{indent}  {rl}")
            else:
                lines.append(f"{indent}- [{head}] {body or '[媒体/附件]'}")
    return lines


def _locate_wechat_file(
    account_dir: str,
    create_time: int,
    file_name: str,
    expected_size: int = 0,
) -> str:
    """Locate downloaded WeChat file under msg/file/<YYYY-MM>/<filename>."""
    if not account_dir or not file_name:
        return ""
    ym = datetime.fromtimestamp(int(create_time)).strftime("%Y-%m") if create_time else ""
    base_dir = os.path.join(account_dir, "msg", "file")
    search_dirs = []
    if ym:
        p = os.path.join(base_dir, ym)
        if os.path.isdir(p):
            search_dirs.append(p)
    if os.path.isdir(base_dir):
        for entry in sorted(os.listdir(base_dir), reverse=True):
            p = os.path.join(base_dir, entry)
            if os.path.isdir(p) and p not in search_dirs:
                search_dirs.append(p)

    stem, ext = os.path.splitext(file_name)
    candidates = [file_name] + [f"{stem}({i}){ext}" for i in range(1, 10)]
    for sdir in search_dirs:
        for cname in candidates:
            full = os.path.join(sdir, cname)
            if os.path.isfile(full):
                if expected_size > 0:
                    try:
                        if abs(os.path.getsize(full) - expected_size) <= 4096:
                            return full
                    except OSError:
                        continue
                else:
                    return full
    # Fallback without strict size match
    for sdir in search_dirs[:3]:
        full = os.path.join(sdir, file_name)
        if os.path.isfile(full):
            return full
    return ""


class Wx4IncrementalExtractor:
    """Extract incremental messages, recalls, small files, and metadata from decrypted DBs."""

    def __init__(
        self,
        decrypted_dir: str,
        owner_wxid: str,
        device_id: str,
        account_dir: str = "",
    ):
        self.decrypted_dir = decrypted_dir
        self.owner_wxid = owner_wxid
        self.device_id = device_id
        self.account_dir = account_dir
        self._conns: dict[str, sqlite3.Connection] = {}
        self.contacts: dict[str, dict] = {}
        self.room_members: dict[str, list[str]] = {}
        self.hash_to_wxid: dict[str, str] = {}
        self.session_info: dict[str, dict] = {}

    def close(self) -> None:
        for c in self._conns.values():
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._conns.clear()

    def __enter__(self) -> "Wx4IncrementalExtractor":
        self._load_metadata()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _open_ro(self, path: str) -> sqlite3.Connection | None:
        if path in self._conns:
            return self._conns[path]
        if not os.path.isfile(path):
            return None
        try:
            con = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
            con.row_factory = sqlite3.Row
            self._conns[path] = con
            return con
        except sqlite3.Error:
            return None

    def _find_db_paths(self) -> tuple[str | None, str | None, list[tuple[str, str]]]:
        contact_p = session_p = None
        msg_dbs: list[tuple[str, str]] = []
        for root, _dirs, files in os.walk(self.decrypted_dir):
            for fname in sorted(files):
                if not fname.endswith(".db"):
                    continue
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, self.decrypted_dir).replace("\\", "/")
                low = fname.lower()
                if low == "contact.db":
                    contact_p = full
                elif low == "session.db":
                    session_p = full
                elif re.match(r"^message(?:_\d+)?\.db$", low):
                    msg_dbs.append((rel, full))
        msg_dbs.sort(key=lambda x: x[0])
        return contact_p, session_p, msg_dbs

    def _register_wxid(self, wxid: str) -> None:
        if wxid:
            h = "Msg_" + hashlib.md5(wxid.encode("utf-8")).hexdigest()
            self.hash_to_wxid.setdefault(h, wxid)

    def _load_metadata(self) -> None:
        contact_p, session_p, msg_dbs = self._find_db_paths()
        self._msg_dbs = msg_dbs
        self._register_wxid("filehelper")
        self._register_wxid(self.owner_wxid)

        if contact_p:
            con = self._open_ro(contact_p)
            if con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for tbl in ("contact", "stranger"):
                    if tbl not in tables:
                        continue
                    try:
                        rows = con.execute(
                            f"SELECT id, username, alias, remark, nick_name FROM {tbl}"
                        ).fetchall()
                    except sqlite3.Error:
                        continue
                    for r in rows:
                        d = dict(r)
                        u = d.get("username") or ""
                        if u:
                            self._register_wxid(u)
                            self.contacts.setdefault(u, d)
                        if d.get("id") is not None:
                            self.contacts.setdefault(f"#id:{d['id']}", d)
                if "chat_room" in tables and "chatroom_member" in tables:
                    try:
                        room_ids = {
                            r["id"]: r["username"]
                            for r in con.execute("SELECT id, username FROM chat_room")
                        }
                        for u in room_ids.values():
                            self._register_wxid(u)
                        for r in con.execute("SELECT room_id, member_id FROM chatroom_member"):
                            room = room_ids.get(r["room_id"])
                            mem = self.contacts.get(f"#id:{r['member_id']}")
                            if room and mem and mem.get("username"):
                                self.room_members.setdefault(room, []).append(mem["username"])
                    except sqlite3.Error:
                        pass

        if session_p:
            con = self._open_ro(session_p)
            if con:
                try:
                    for r in con.execute("SELECT * FROM SessionTable"):
                        d = dict(r)
                        u = d.get("username") or ""
                        if u:
                            self._register_wxid(u)
                            self.session_info[u] = d
                except sqlite3.Error:
                    pass

        for _rel, path in msg_dbs:
            con = self._open_ro(path)
            if not con:
                continue
            try:
                for r in con.execute("SELECT user_name FROM Name2Id"):
                    if r[0]:
                        self._register_wxid(r[0])
            except sqlite3.Error:
                pass

    def canonical_name_of(self, username: str) -> str:
        if not username:
            return ""
        if username == "filehelper":
            return "文件传输助手"
        if username == self.owner_wxid:
            c = self.contacts.get(username)
            return (c.get("nick_name") or c.get("remark") or "我") if c else "我"
        c = self.contacts.get(username)
        if c:
            for k in ("remark", "nick_name", "alias", "username"):
                if c.get(k):
                    return str(c[k])
        return username

    def nick_name_of(self, username: str) -> str:
        if not username:
            return ""
        if username == "filehelper":
            return "文件传输助手"
        if username == self.owner_wxid:
            return "我"
        c = self.contacts.get(username)
        if c:
            for k in ("nick_name", "remark", "alias", "username"):
                if c.get(k):
                    return str(c[k])
        return username

    def session_display_of(self, username: str) -> str:
        if username == "filehelper":
            return "文件传输助手"
        n = self.canonical_name_of(username)
        if n == username and username.endswith("@chatroom"):
            members = self.room_members.get(username) or []
            if members:
                names = [self.canonical_name_of(m) for m in members[:3]]
                return f"{'、'.join(names)}({len(members)}人)"
            return username.replace("@chatroom", "")
        return n

    def _parse_message_row(
        self,
        row: sqlite3.Row,
        id2name: dict[int, str],
        session_wxid: str,
        rules: SharedRules,
    ) -> tuple[dict, bool]:
        """Parse one SQLite row into a normalized v2 message event.

        Returns (event_dict, is_recall_only_signal).
        """
        raw_type = row["local_type"]
        mtype = wx4_reader.normalize_local_type(raw_type)
        content = wx4_reader.decode_content(row["message_content"], row["compress_content"])
        sender_wxid = id2name.get(row["real_sender_id"], "") or ""

        if content[:1] and "\n" in content[:80]:
            head, rest = content.split("\n", 1)
            if head.endswith(":"):
                maybe = head[:-1].strip()
                if maybe and ("@" in maybe or maybe.startswith("wxid_")) and " " not in maybe:
                    if not sender_wxid:
                        sender_wxid = maybe
                    content = rest

        is_sender = 1 if (sender_wxid and sender_wxid == self.owner_wxid) else 0
        if not sender_wxid and session_wxid in (self.owner_wxid, "filehelper"):
            # Fallback for self-chat if sender omitted
            sender_wxid = self.owner_wxid
            is_sender = 1

        canonical_sender = "我" if is_sender else (self.canonical_name_of(sender_wxid) or "系统")
        sender_nick = "我" if is_sender else (self.nick_name_of(sender_wxid) or "系统")
        ctime = int(row["create_time"] or 0)
        server_id = int(row["server_id"] or 0)
        sort_seq = int(row["sort_seq"] or 0)

        packed = bytes(row["packed_info_data"]) if row["packed_info_data"] else b""
        md5s = [x.decode() for x in RE_MD5_BYTES.findall(packed)]
        if not md5s and content:
            md5s = RE_MD5_STR.findall(content)
        md5s = list(dict.fromkeys(md5s))

        kind = wx4_reader.TYPE_NAMES.get(mtype, f"其他({mtype})")
        text = content
        extra: dict = {}
        file_name = ""
        file_local_path = ""
        file_content: str | None = None
        is_recalled = 0

        if mtype == 1:
            kind = "text"
            text = content
        elif mtype == 3:
            kind = "image"
            text = "[图片]"
        elif mtype in (43, 62):
            kind = "video"
            text = "[视频]"
        elif mtype == 34:
            kind = "voice"
            root = wx4_reader._xml(content)
            sec = wx4_reader._txt(root, "voicelength")
            dur = f"{int(sec) // 1000} 秒" if sec.isdigit() else ""
            text = f"[语音 {dur}]".strip() if dur else "[语音]"
            extra["voice_length"] = sec
        elif mtype in (47, 11000):
            kind = "emoji"
            text = "[动画表情]"
        elif mtype == 42:
            kind = "card"
            text = f"[名片] {wx4_reader._txt(wx4_reader._xml(content), 'nickname')}"
        elif mtype == 48:
            kind = "location"
            root = wx4_reader._xml(content)
            text = f"[位置] {wx4_reader._txt(root, 'poiname')} {wx4_reader._txt(root, 'label')}".strip()
        elif mtype == 50:
            kind = "voip"
            text = "[音视频通话]"
        elif mtype in (10000, 10002):
            kind = "system"
            sys_txt = wx4_reader.Wx4Data._system_text(content)
            text = sys_txt
            if any(p in content or p in sys_txt for p in RECALL_PHRASES):
                is_recalled = 1
        elif mtype == 49:
            root = wx4_reader._xml(content)
            if root is None:
                kind = "other"
                text = "[应用消息]"
            else:
                sub = wx4_reader._txt(root, "type")
                sub_i = int(sub) if sub.isdigit() else 0
                title = wx4_reader._txt(root, "title")
                desc = wx4_reader._txt(root, "des")
                url = wx4_reader._txt(root, "url")
                extra.update({"appmsg_type": sub_i, "title": title, "url": url})

                if sub_i == 57:
                    kind = "quote"
                    refer = wx4_reader._find(root, "refermsg")
                    if refer is not None:
                        rname = wx4_reader._txt(refer, "displayname")
                        rtext = wx4_reader.Wx4Data._refer_text(wx4_reader._txt(refer, "content"))
                        extra["refer_from"] = wx4_reader._txt(refer, "fromusr")
                        text = f"{title or content}\n  ↳ {rname}: {rtext}"
                    else:
                        text = title or "[引用消息]"
                elif sub_i in (19, 20, 7, 14):
                    kind = "chatrecord"
                    rec = wx4_reader._find(root, "recorditem")
                    expanded = _expand_recorditem(rec.text if rec is not None else "")
                    if expanded:
                        text = f"[合并转发] {title or '聊天记录'}\n" + "\n".join(expanded)
                    else:
                        text = f"[聊天记录] {title}"
                elif sub_i == 6:
                    kind = "file"
                    attach = wx4_reader._find(root, "appattach")
                    fname = (wx4_reader._txt(attach, "filename") if attach is not None else "") or title
                    fsize_str = wx4_reader._txt(attach, "totallen") if attach is not None else ""
                    fsize = int(fsize_str) if fsize_str.isdigit() else 0
                    file_name = fname or title or desc or "unknown_file"
                    extra["file_size"] = fsize
                    file_local_path = _locate_wechat_file(
                        self.account_dir, ctime, file_name, expected_size=fsize
                    )
                    stf_cfg = rules.small_text_file or {}
                    if (
                        stf_cfg.get("enabled", True)
                        and file_local_path
                        and os.path.isfile(file_local_path)
                    ):
                        ext = os.path.splitext(file_name)[1].lower()
                        allowed_exts = {e.lower() for e in (stf_cfg.get("extensions") or [])}
                        max_bytes = int(stf_cfg.get("max_bytes", 65536))
                        try:
                            real_sz = os.path.getsize(file_local_path)
                            if ext in allowed_exts and 0 < real_sz <= max_bytes:
                                with open(file_local_path, "rb") as ff:
                                    raw_bytes = ff.read(max_bytes + 1)
                                if len(raw_bytes) <= max_bytes:
                                    file_content = _decode_small_text(raw_bytes)
                        except OSError:
                            pass
                    size_tag = f" ({fsize} B)" if fsize else ""
                    text = f"[文件] {file_name}{size_tag}"
                elif sub_i == 5:
                    kind = "link"
                    link_part = f"[{title or url}]({url})" if url else (title or "[链接]")
                    text = f"[链接] {link_part}" + (f"\n摘要: {desc}" if desc else "")
                else:
                    sub_name = wx4_reader.APPMSG_SUBTYPE.get(sub_i, f"应用消息({sub})")
                    kind = "appmsg"
                    text = f"[{sub_name}] {title} {desc}".strip()

        msg_uid = build_msg_uid(server_id, ctime, mtype, sender_wxid, text)
        ev = {
            "v": 2,
            "ev": "msg",
            "device_id": self.device_id,
            "session_wxid": session_wxid,
            "msg_uid": msg_uid,
            "server_id": server_id,
            "create_time": ctime,
            "sort_seq": sort_seq,
            "sender_wxid": sender_wxid,
            "sender_name": sender_nick,
            "canonical_sender_name": canonical_sender,
            "is_sender": is_sender,
            "msg_type": mtype,
            "kind": kind,
            "text": text,
            "is_recalled": is_recalled,
            "file_name": file_name,
            "file_local_path": file_local_path,
            "file_content": file_content,
            "extra": extra,
            "media_md5s": md5s if mtype in (3, 43, 62) else [],
        }
        return ev, bool(mtype == 10002 and RE_NEWMSGID.search(content))

    def extract_incremental(
        self,
        watermarks: dict,
        rules: SharedRules,
        now_ts: int | None = None,
    ) -> list[dict]:
        """Extract new messages, recall updates, and updated session metadata."""
        now_ts = int(now_ts or time.time())
        last_sync_ts = int(watermarks.get("last_sync_ts") or now_ts)
        recall_floor = min(last_sync_ts - 300, now_ts - 1800)
        tables_wm: dict = watermarks.setdefault("tables", {})
        meta_seen: dict[str, str] = watermarks.setdefault("session_display_seen", {})

        events: list[dict] = []
        emitted_sessions: set[str] = set()

        for db_rel, db_path in self._msg_dbs:
            con = self._open_ro(db_path)
            if con is None:
                continue
            try:
                id2name = {
                    r[0]: r[1] for r in con.execute("SELECT rowid, user_name FROM Name2Id")
                }
            except sqlite3.Error:
                id2name = {}

            msg_tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'"
                ).fetchall()
            ]
            for tbl in msg_tables:
                session_wxid = self.hash_to_wxid.get(tbl, "")
                if not session_wxid:
                    continue
                if rules.is_ignored(session_wxid, self.owner_wxid):
                    continue

                wm_key = f"{db_rel}::{tbl}"
                wm = tables_wm.get(wm_key) or {"last_local_id": 0, "row_count": 0}
                prev_local_id = int(wm.get("last_local_id") or 0)

                try:
                    stat_row = con.execute(
                        f'SELECT COUNT(*) AS cnt, COALESCE(MAX(local_id), 0) AS mx FROM "{tbl}"'
                    ).fetchone()
                except sqlite3.Error:
                    continue
                cur_max_id = int(stat_row["mx"])
                cur_cnt = int(stat_row["cnt"])
                if cur_cnt == 0:
                    continue

                # Handle table rebuild / local_id reset cleanly
                if cur_max_id < prev_local_id:
                    prev_local_id = 0

                rows = con.execute(
                    f'SELECT local_id, server_id, local_type, sort_seq, real_sender_id, '
                    f'create_time, message_content, compress_content, packed_info_data '
                    f'FROM "{tbl}" WHERE local_id > ? ORDER BY local_id ASC',
                    (prev_local_id,),
                ).fetchall()

                table_touched = False
                max_seen_id = prev_local_id
                for r in rows:
                    max_seen_id = max(max_seen_id, int(r["local_id"]))
                    ev, is_10002_recall = self._parse_message_row(
                        r, id2name, session_wxid, rules
                    )
                    if is_10002_recall:
                        content_raw = wx4_reader.decode_content(
                            r["message_content"], r["compress_content"]
                        )
                        m_id = RE_NEWMSGID.search(content_raw)
                        if m_id:
                            events.append(
                                {
                                    "v": 2,
                                    "ev": "msg_recall",
                                    "device_id": self.device_id,
                                    "session_wxid": session_wxid,
                                    "msg_uid": f"svr:{m_id.group(1)}",
                                    "observed_at": int(r["create_time"] or now_ts),
                                }
                            )
                    events.append(ev)
                    table_touched = True

                # Dynamic backscan window for in-place recalls (10000) or missed 10002
                if prev_local_id > 0:
                    recent_rows = con.execute(
                        f'SELECT local_id, server_id, local_type, create_time, '
                        f'message_content, compress_content '
                        f'FROM "{tbl}" WHERE local_id <= ? AND create_time >= ? '
                        f'AND local_type IN (10000, 10002)',
                        (prev_local_id, recall_floor),
                    ).fetchall()
                    for rr in recent_rows:
                        c_dec = wx4_reader.decode_content(
                            rr["message_content"], rr["compress_content"]
                        )
                        mtype = wx4_reader.normalize_local_type(rr["local_type"])
                        if mtype == 10002:
                            m_id = RE_NEWMSGID.search(c_dec)
                            if m_id:
                                events.append(
                                    {
                                        "v": 2,
                                        "ev": "msg_recall",
                                        "device_id": self.device_id,
                                        "session_wxid": session_wxid,
                                        "msg_uid": f"svr:{m_id.group(1)}",
                                        "observed_at": int(rr["create_time"] or now_ts),
                                    }
                                )
                        elif mtype == 10000 and any(p in c_dec for p in RECALL_PHRASES):
                            sid = int(rr["server_id"] or 0)
                            if sid > 0:
                                events.append(
                                    {
                                        "v": 2,
                                        "ev": "msg_recall",
                                        "device_id": self.device_id,
                                        "session_wxid": session_wxid,
                                        "msg_uid": f"svr:{sid}",
                                        "observed_at": int(rr["create_time"] or now_ts),
                                    }
                                )

                disp = self.session_display_of(session_wxid)
                if (table_touched or meta_seen.get(session_wxid) != disp) and session_wxid not in emitted_sessions:
                    events.append(
                        {
                            "v": 2,
                            "ev": "session_meta",
                            "device_id": self.device_id,
                            "session_wxid": session_wxid,
                            "display_name": disp,
                            "proposed_stable_dir": safe_name(disp),
                            "is_group": 1 if session_wxid.endswith("@chatroom") else 0,
                            "observed_at": now_ts,
                        }
                    )
                    meta_seen[session_wxid] = disp
                    emitted_sessions.add(session_wxid)

                tables_wm[wm_key] = {
                    "last_local_id": max_seen_id,
                    "row_count": cur_cnt,
                }

        watermarks["last_sync_ts"] = now_ts
        return events
