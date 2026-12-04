# -*- coding: utf-8 -*-
"""Authoritative SQLite + FTS5 archive database, monotonic merge, and AI query layer."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import json
import os
import re
import sqlite3
import time

from .config import SharedRules
from .utils import safe_name

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS sessions (
    session_wxid       TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL,
    stable_dir         TEXT NOT NULL UNIQUE,
    dir_origin_ts      INTEGER NOT NULL DEFAULT 0,
    dir_origin_device  TEXT NOT NULL DEFAULT '',
    is_group           INTEGER NOT NULL DEFAULT 0,
    tier               TEXT NOT NULL DEFAULT 'primary',
    last_msg_time      INTEGER NOT NULL DEFAULT 0,
    msg_count          INTEGER NOT NULL DEFAULT 0,
    meta_updated_at    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    session_wxid          TEXT NOT NULL,
    msg_uid               TEXT NOT NULL,
    server_id             INTEGER NOT NULL DEFAULT 0,
    create_time           INTEGER NOT NULL,
    sort_seq              INTEGER NOT NULL DEFAULT 0,
    sender_wxid           TEXT NOT NULL DEFAULT '',
    sender_name           TEXT NOT NULL DEFAULT '',
    canonical_sender_name TEXT NOT NULL DEFAULT '',
    is_sender             INTEGER NOT NULL DEFAULT 0,
    msg_type              INTEGER NOT NULL,
    kind                  TEXT NOT NULL,
    text                  TEXT NOT NULL DEFAULT '',
    is_recalled           INTEGER NOT NULL DEFAULT 0,
    file_name             TEXT NOT NULL DEFAULT '',
    file_local_path       TEXT NOT NULL DEFAULT '',
    file_content          TEXT DEFAULT NULL,
    extra_json            TEXT NOT NULL DEFAULT '{}',
    media_md5s            TEXT NOT NULL DEFAULT '[]',
    transcript            TEXT DEFAULT NULL,
    ocr_text              TEXT DEFAULT NULL,
    image_caption         TEXT DEFAULT NULL,
    source_device         TEXT NOT NULL,
    inserted_at           INTEGER NOT NULL,
    UNIQUE(session_wxid, msg_uid)
);

CREATE INDEX IF NOT EXISTS idx_msg_session_time
    ON messages(session_wxid, create_time, sort_seq, id);
CREATE INDEX IF NOT EXISTS idx_msg_time
    ON messages(create_time);
CREATE INDEX IF NOT EXISTS idx_msg_sender
    ON messages(sender_wxid, create_time);
CREATE INDEX IF NOT EXISTS idx_msg_file_name
    ON messages(file_name) WHERE file_name != '';

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    file_name,
    file_content,
    transcript,
    ocr_text,
    image_caption,
    sender_name,
    canonical_sender_name,
    content='messages',
    content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS trg_msg_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(
        rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        new.id, new.text, new.file_name, COALESCE(new.file_content, ''),
        COALESCE(new.transcript, ''), COALESCE(new.ocr_text, ''), COALESCE(new.image_caption, ''),
        new.sender_name, new.canonical_sender_name
    );
END;

CREATE TRIGGER IF NOT EXISTS trg_msg_au
AFTER UPDATE OF text, file_name, file_content, transcript, ocr_text, image_caption, sender_name, canonical_sender_name ON messages BEGIN
    INSERT INTO messages_fts(
        messages_fts, rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        'delete', old.id, old.text, old.file_name, COALESCE(old.file_content, ''),
        COALESCE(old.transcript, ''), COALESCE(old.ocr_text, ''), COALESCE(old.image_caption, ''),
        old.sender_name, old.canonical_sender_name
    );
    INSERT INTO messages_fts(
        rowid, text, file_name, file_content,
        transcript, ocr_text, image_caption,
        sender_name, canonical_sender_name
    ) VALUES (
        new.id, new.text, new.file_name, COALESCE(new.file_content, ''),
        COALESCE(new.transcript, ''), COALESCE(new.ocr_text, ''), COALESCE(new.image_caption, ''),
        new.sender_name, new.canonical_sender_name
    );
END;

CREATE TABLE IF NOT EXISTS media_refs (
    media_md5      TEXT NOT NULL,
    session_wxid   TEXT NOT NULL,
    rel_path       TEXT NOT NULL,
    PRIMARY KEY(media_md5, session_wxid)
);

CREATE INDEX IF NOT EXISTS idx_media_refs_session
    ON media_refs(session_wxid);

CREATE TABLE IF NOT EXISTS render_state (
    session_wxid   TEXT NOT NULL,
    month_key      TEXT NOT NULL,
    tier           TEXT NOT NULL,
    rel_path       TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    msg_count      INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY(session_wxid, month_key)
);
"""


def month_key_of(ts: int) -> str:
    if not ts:
        return "1970-01"
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m")


def _wxid_suffix(session_wxid: str) -> str:
    return hashlib.md5(session_wxid.encode("utf-8")).hexdigest()[:6]


def _fts_phrase(query: str) -> str:
    escaped = query.replace('"', '""')
    return f'"{escaped}"'


def _escape_like(query: str) -> str:
    return query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class ArchiveDB:
    """Encapsulates SQLite + FTS5 persistence, monotonic merge, and queries."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "ArchiveDB":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Deterministic cross-device stable_dir arbitration
    # ------------------------------------------------------------------
    def _allocate_unique_dir(self, base_name: str, session_wxid: str) -> str:
        """Allocate a unique stable_dir, bumping any lexically larger collider."""
        base = safe_name(base_name)
        row = self.conn.execute(
            "SELECT session_wxid FROM sessions WHERE stable_dir = ? AND session_wxid != ?",
            (base, session_wxid),
        ).fetchone()
        if row is None:
            return base

        other_wxid = row["session_wxid"]
        if session_wxid < other_wxid:
            # Current session wins the bare base name; move other to suffixed name deterministically.
            other_new = f"{base}_{_wxid_suffix(other_wxid)}"
            self.conn.execute(
                "UPDATE sessions SET stable_dir = ? WHERE session_wxid = ?",
                (other_new, other_wxid),
            )
            return base
        return f"{base}_{_wxid_suffix(session_wxid)}"

    def _upsert_session_meta(
        self,
        session_wxid: str,
        display_name: str,
        proposed_dir: str,
        is_group: bool,
        observed_at: int,
        device_id: str,
        rules: SharedRules,
        owner_wxid: str,
    ) -> bool:
        """Upsert session metadata with deterministic cross-device stable_dir arbitration.

        Returns True if stable_dir or tier changed for an existing session.
        """
        tier = rules.resolve_tier(session_wxid, is_group, owner_wxid)
        override_dir = rules.dir_overrides.get(session_wxid)
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE session_wxid = ?",
            (session_wxid,),
        ).fetchone()

        if row is None:
            cand_base = safe_name(override_dir or proposed_dir or display_name or session_wxid)
            stable_dir = self._allocate_unique_dir(cand_base, session_wxid)
            self.conn.execute(
                "INSERT INTO sessions("
                "session_wxid, display_name, stable_dir, dir_origin_ts, dir_origin_device, "
                "is_group, tier, last_msg_time, msg_count, meta_updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)",
                (
                    session_wxid,
                    display_name or session_wxid,
                    stable_dir,
                    int(observed_at),
                    device_id or "",
                    1 if is_group else 0,
                    tier,
                    int(observed_at),
                ),
            )
            return False

        changed_layout = False
        new_display = row["display_name"]
        new_meta_ts = row["meta_updated_at"]
        if display_name and int(observed_at) >= int(row["meta_updated_at"]):
            new_display = display_name
            new_meta_ts = int(observed_at)

        new_dir = row["stable_dir"]
        new_origin_ts = int(row["dir_origin_ts"])
        new_origin_dev = str(row["dir_origin_device"] or "")

        if override_dir:
            target_dir = self._allocate_unique_dir(override_dir, session_wxid)
            if target_dir != new_dir:
                new_dir = target_dir
                changed_layout = True
        else:
            cand_key = (int(observed_at), str(device_id or ""))
            cur_key = (new_origin_ts, new_origin_dev)
            if cur_key[0] == 0 or cand_key < cur_key:
                new_origin_ts, new_origin_dev = cand_key
                cand_dir = self._allocate_unique_dir(
                    proposed_dir or display_name or session_wxid, session_wxid
                )
                if cand_dir != new_dir:
                    new_dir = cand_dir
                    changed_layout = True

        if tier != row["tier"]:
            changed_layout = True

        self.conn.execute(
            "UPDATE sessions SET display_name=?, stable_dir=?, dir_origin_ts=?, "
            "dir_origin_device=?, is_group=?, tier=?, meta_updated_at=? "
            "WHERE session_wxid=?",
            (
                new_display,
                new_dir,
                new_origin_ts,
                new_origin_dev,
                1 if is_group else int(row["is_group"]),
                tier,
                new_meta_ts,
                session_wxid,
            ),
        )
        return changed_layout

    # ------------------------------------------------------------------
    # Event ingestion (single atomic transaction)
    # ------------------------------------------------------------------
    def ingest_events(
        self,
        events: list[dict],
        rules: SharedRules,
        owner_wxid: str = "",
    ) -> set[tuple[str, str]]:
        """Monotonically ingest events and return dirty (session_wxid, month_key) pairs."""
        dirty_months: set[tuple[str, str]] = set()
        touched_sessions: set[str] = set()
        now_ts = int(time.time())

        if not events:
            return dirty_months

        # Process session_meta first so sessions exist and stable_dir is settled cleanly
        meta_events = [e for e in events if e.get("ev") == "session_meta"]
        msg_events = [e for e in events if e.get("ev") == "msg"]
        recall_events = [e for e in events if e.get("ev") == "msg_recall"]

        with self.conn:
            for ev in meta_events:
                swxid = ev.get("session_wxid", "")
                if not swxid:
                    continue
                layout_changed = self._upsert_session_meta(
                    session_wxid=swxid,
                    display_name=ev.get("display_name") or swxid,
                    proposed_dir=ev.get("proposed_stable_dir") or ev.get("display_name") or swxid,
                    is_group=bool(ev.get("is_group")),
                    observed_at=int(ev.get("observed_at") or now_ts),
                    device_id=str(ev.get("device_id") or ""),
                    rules=rules,
                    owner_wxid=owner_wxid,
                )
                if layout_changed:
                    for mk in self.session_months(swxid):
                        dirty_months.add((swxid, mk))

            for ev in msg_events:
                swxid = ev.get("session_wxid", "")
                muid = ev.get("msg_uid", "")
                if not swxid or not muid:
                    continue
                ctime = int(ev.get("create_time") or 0)
                if self.conn.execute(
                    "SELECT 1 FROM sessions WHERE session_wxid = ?", (swxid,)
                ).fetchone() is None:
                    self._upsert_session_meta(
                        session_wxid=swxid,
                        display_name=swxid,
                        proposed_dir=swxid,
                        is_group=swxid.endswith("@chatroom"),
                        observed_at=ctime or now_ts,
                        device_id=str(ev.get("device_id") or ""),
                        rules=rules,
                        owner_wxid=owner_wxid,
                    )

                extra_s = json.dumps(ev.get("extra") or {}, ensure_ascii=False)
                md5s_s = json.dumps(ev.get("media_md5s") or [], ensure_ascii=False)
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO messages("
                    "session_wxid, msg_uid, server_id, create_time, sort_seq, "
                    "sender_wxid, sender_name, canonical_sender_name, is_sender, "
                    "msg_type, kind, text, is_recalled, file_name, file_local_path, "
                    "file_content, extra_json, media_md5s, source_device, inserted_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        swxid,
                        muid,
                        int(ev.get("server_id") or 0),
                        ctime,
                        int(ev.get("sort_seq") or 0),
                        ev.get("sender_wxid") or "",
                        ev.get("sender_name") or "",
                        ev.get("canonical_sender_name") or ev.get("sender_name") or "",
                        1 if ev.get("is_sender") else 0,
                        int(ev.get("msg_type") or 0),
                        ev.get("kind") or "text",
                        ev.get("text") or "",
                        1 if ev.get("is_recalled") else 0,
                        ev.get("file_name") or "",
                        ev.get("file_local_path") or "",
                        ev.get("file_content"),
                        extra_s,
                        md5s_s,
                        ev.get("device_id") or "",
                        now_ts,
                    ),
                )
                if cur.rowcount > 0:
                    dirty_months.add((swxid, month_key_of(ctime)))
                    touched_sessions.add(swxid)
                else:
                    # Enrich missing file_content or media_md5s if another device captured them
                    existing = self.conn.execute(
                        "SELECT id, file_content, media_md5s, is_recalled FROM messages "
                        "WHERE session_wxid=? AND msg_uid=?",
                        (swxid, muid),
                    ).fetchone()
                    if existing is not None:
                        need_update = False
                        new_fc = existing["file_content"]
                        new_md5s = existing["media_md5s"]
                        new_rec = existing["is_recalled"]
                        if new_fc is None and ev.get("file_content") is not None:
                            new_fc = ev.get("file_content")
                            need_update = True
                        if (not new_md5s or new_md5s == "[]") and ev.get("media_md5s"):
                            new_md5s = md5s_s
                            need_update = True
                        if not new_rec and ev.get("is_recalled"):
                            new_rec = 1
                            need_update = True
                        if need_update:
                            self.conn.execute(
                                "UPDATE messages SET file_content=?, media_md5s=?, is_recalled=? "
                                "WHERE id=?",
                                (new_fc, new_md5s, new_rec, existing["id"]),
                            )
                            dirty_months.add((swxid, month_key_of(ctime)))

            for ev in recall_events:
                swxid = ev.get("session_wxid", "")
                muid = ev.get("msg_uid", "")
                if not swxid or not muid:
                    continue
                row = self.conn.execute(
                    "SELECT id, create_time, is_recalled FROM messages "
                    "WHERE session_wxid=? AND msg_uid=?",
                    (swxid, muid),
                ).fetchone()
                if row is not None and not row["is_recalled"]:
                    self.conn.execute(
                        "UPDATE messages SET is_recalled = 1 WHERE id = ?",
                        (row["id"],),
                    )
                    dirty_months.add((swxid, month_key_of(row["create_time"])))

            for swxid in touched_sessions:
                agg = self.conn.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(MAX(create_time), 0) AS mx "
                    "FROM messages WHERE session_wxid = ?",
                    (swxid,),
                ).fetchone()
                self.conn.execute(
                    "UPDATE sessions SET msg_count=?, last_msg_time=? WHERE session_wxid=?",
                    (int(agg["cnt"]), int(agg["mx"]), swxid),
                )

        return dirty_months

    def reconcile_rules(self, rules: SharedRules, owner_wxid: str = "") -> set[tuple[str, str]]:
        """Apply current rules.json tier and dir_overrides to all stored sessions."""
        dirty: set[tuple[str, str]] = set()
        rows = self.conn.execute("SELECT * FROM sessions").fetchall()
        with self.conn:
            for r in rows:
                swxid = r["session_wxid"]
                new_tier = rules.resolve_tier(swxid, bool(r["is_group"]), owner_wxid)
                override_dir = rules.dir_overrides.get(swxid)
                new_dir = r["stable_dir"]
                if override_dir:
                    cand = self._allocate_unique_dir(override_dir, swxid)
                    if cand != new_dir:
                        new_dir = cand
                if new_tier != r["tier"] or new_dir != r["stable_dir"]:
                    self.conn.execute(
                        "UPDATE sessions SET tier=?, stable_dir=? WHERE session_wxid=?",
                        (new_tier, new_dir, swxid),
                    )
                    for mk in self.session_months(swxid):
                        dirty.add((swxid, mk))
        return dirty

    def session_months(self, session_wxid: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT strftime('%Y-%m', create_time, 'unixepoch', 'localtime') AS mk "
            "FROM messages WHERE session_wxid = ? ORDER BY mk ASC",
            (session_wxid,),
        ).fetchall()
        return [r["mk"] for r in rows if r["mk"]]

    def get_session(self, session_wxid: str) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM sessions WHERE session_wxid = ?", (session_wxid,)
        ).fetchone()
        return dict(r) if r else None

    def get_month_messages(self, session_wxid: str, month_key: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM messages "
            "WHERE session_wxid = ? "
            "AND strftime('%Y-%m', create_time, 'unixepoch', 'localtime') = ? "
            "ORDER BY create_time ASC, sort_seq ASC, id ASC",
            (session_wxid, month_key),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_primary_media_candidates(
        self, dirty_months: set[tuple[str, str]], include_all_tiers: bool = False
    ) -> list[dict]:
        """Fetch primary-tier (or all-tier) image/video messages for specified (session, month) pairs."""
        if not dirty_months:
            return []
        out: list[dict] = []
        for swxid, mk in sorted(dirty_months):
            sess = self.get_session(swxid)
            if not sess or (not include_all_tiers and sess["tier"] != "primary"):
                continue
            rows = self.conn.execute(
                "SELECT id, session_wxid, msg_uid, create_time, msg_type, media_md5s "
                "FROM messages "
                "WHERE session_wxid = ? "
                "AND strftime('%Y-%m', create_time, 'unixepoch', 'localtime') = ? "
                "AND msg_type IN (3, 43, 62)",
                (swxid, mk),
            ).fetchall()
            for r in rows:
                d = dict(r)
                try:
                    d["md5_list"] = json.loads(d["media_md5s"] or "[]")
                except ValueError:
                    d["md5_list"] = []
                if d["md5_list"]:
                    out.append(d)
        return out

    # ------------------------------------------------------------------
    # Media reference tracking & manual orphan cleanup
    # ------------------------------------------------------------------
    def register_media_ref(self, media_md5: str, session_wxid: str, rel_path: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO media_refs(media_md5, session_wxid, rel_path) "
                "VALUES (?, ?, ?)",
                (media_md5, session_wxid, rel_path.replace("\\", "/")),
            )

    def get_media_rel_map(self) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT DISTINCT media_md5, rel_path FROM media_refs"
        ).fetchall()
        return {r["media_md5"]: r["rel_path"] for r in rows}

    def scan_orphan_media(self, media_root: str) -> list[dict]:
        """Find media files referenced only by non-primary sessions (or no sessions)."""
        active_rows = self.conn.execute(
            "SELECT DISTINCT mr.rel_path FROM media_refs mr "
            "JOIN sessions s ON s.session_wxid = mr.session_wxid "
            "WHERE s.tier = 'primary'"
        ).fetchall()
        active_rels = {r["rel_path"].replace("\\", "/") for r in active_rows}

        orphans: list[dict] = []
        if not os.path.isdir(media_root):
            return orphans
        vault_parent = os.path.dirname(os.path.dirname(os.path.abspath(media_root)))
        for root, _dirs, files in os.walk(media_root):
            for fname in files:
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, vault_parent).replace("\\", "/")
                if rel not in active_rels:
                    try:
                        sz = os.path.getsize(full)
                    except OSError:
                        sz = 0
                    orphans.append({"rel_path": rel, "full_path": full, "bytes": sz})
        orphans.sort(key=lambda x: x["rel_path"])
        return orphans

    def clean_orphan_media(self, media_root: str) -> dict:
        """Delete orphan media files and purge non-primary media_refs entries."""
        orphans = self.scan_orphan_media(media_root)
        deleted = 0
        freed_bytes = 0
        for item in orphans:
            try:
                os.remove(item["full_path"])
                deleted += 1
                freed_bytes += item["bytes"]
            except OSError:
                continue
        with self.conn:
            self.conn.execute(
                "DELETE FROM media_refs WHERE session_wxid IN ("
                "SELECT session_wxid FROM sessions WHERE tier != 'primary')"
            )
        return {"deleted_files": deleted, "freed_bytes": freed_bytes}

    # ------------------------------------------------------------------
    # AI retrieval methods (reused by CLI and MCP Server)
    # ------------------------------------------------------------------
    def list_sessions(
        self,
        query: str | None = None,
        tier: str = "primary",
        limit: int = 20,
    ) -> list[dict]:
        sql = "SELECT * FROM sessions WHERE msg_count > 0"
        params: list = []
        if tier != "all":
            sql += " AND tier = ?"
            params.append(tier)
        if query:
            sql += " AND (display_name LIKE ? ESCAPE '\\' OR session_wxid LIKE ? ESCAPE '\\')"
            like = f"%{_escape_like(query)}%"
            params.extend([like, like])
        sql += " ORDER BY last_msg_time DESC LIMIT ?"
        params.append(min(max(int(limit or 20), 1), 5000))
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def search_messages(
        self,
        query: str,
        session_wxid: str | None = None,
        tier: str = "primary",
        start_time: int | None = None,
        end_time: int | None = None,
        sender: str | None = None,
        only_files: bool = False,
        limit: int = 20,
    ) -> list[dict]:
        q = (query or "").strip()
        if not q:
            return []
        capped_limit = min(max(int(limit or 20), 1), 30)

        where = ["1=1"]
        params: list = []
        if tier != "all":
            where.append("s.tier = ?")
            params.append(tier)
        if session_wxid:
            where.append("m.session_wxid = ?")
            params.append(session_wxid)
        if start_time is not None:
            where.append("m.create_time >= ?")
            params.append(int(start_time))
        if end_time is not None:
            where.append("m.create_time <= ?")
            params.append(int(end_time))
        if sender:
            like_s = f"%{_escape_like(sender)}%"
            where.append(
                "(m.sender_name LIKE ? ESCAPE '\\' OR m.canonical_sender_name LIKE ? ESCAPE '\\' OR m.sender_wxid = ?)"
            )
            params.extend([like_s, like_s, sender])
        if only_files:
            where.append("m.file_name != ''")

        if len(q) >= 3:
            sql = (
                "SELECT m.*, s.display_name AS session_display, s.tier AS session_tier "
                "FROM messages_fts f "
                "JOIN messages m ON m.id = f.rowid "
                "JOIN sessions s ON s.session_wxid = m.session_wxid "
                f"WHERE messages_fts MATCH ? AND {' AND '.join(where)} "
                "ORDER BY m.create_time DESC LIMIT ?"
            )
            full_params = [_fts_phrase(q), *params, capped_limit]
        else:
            like_q = f"%{_escape_like(q)}%"
            sql = (
                "SELECT m.*, s.display_name AS session_display, s.tier AS session_tier "
                "FROM messages m "
                "JOIN sessions s ON s.session_wxid = m.session_wxid "
                f"WHERE {' AND '.join(where)} AND ("
                "m.text LIKE ? ESCAPE '\\' OR "
                "m.file_name LIKE ? ESCAPE '\\' OR "
                "COALESCE(m.file_content, '') LIKE ? ESCAPE '\\' OR "
                "m.sender_name LIKE ? ESCAPE '\\' OR "
                "m.canonical_sender_name LIKE ? ESCAPE '\\'"
                ") ORDER BY m.create_time DESC LIMIT ?"
            )
            full_params = [*params, like_q, like_q, like_q, like_q, like_q, capped_limit]

        return [dict(r) for r in self.conn.execute(sql, full_params).fetchall()]

    def get_message_context(
        self,
        session_wxid: str,
        anchor_id: int,
        before: int = 10,
        after: int = 10,
    ) -> list[dict]:
        anchor = self.conn.execute(
            "SELECT id, create_time, sort_seq FROM messages WHERE session_wxid=? AND id=?",
            (session_wxid, int(anchor_id)),
        ).fetchone()
        if anchor is None:
            return []
        ct, sq, aid = anchor["create_time"], anchor["sort_seq"], anchor["id"]
        prev_rows = self.conn.execute(
            "SELECT * FROM messages WHERE session_wxid=? AND ("
            "create_time < ? OR (create_time = ? AND (sort_seq < ? OR (sort_seq = ? AND id < ?)))"
            ") ORDER BY create_time DESC, sort_seq DESC, id DESC LIMIT ?",
            (session_wxid, ct, ct, sq, sq, aid, int(before)),
        ).fetchall()
        next_rows = self.conn.execute(
            "SELECT * FROM messages WHERE session_wxid=? AND ("
            "create_time > ? OR (create_time = ? AND (sort_seq > ? OR (sort_seq = ? AND id >= ?)))"
            ") ORDER BY create_time ASC, sort_seq ASC, id ASC LIMIT ?",
            (session_wxid, ct, ct, sq, sq, aid, int(after) + 1),
        ).fetchall()
        combined = list(reversed(prev_rows)) + list(next_rows)
        return [dict(r) for r in combined]

    def get_session_timeline(
        self,
        session_wxid: str,
        start_time: int | None = None,
        end_time: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        where = ["session_wxid = ?"]
        params: list = [session_wxid]
        if start_time is not None:
            where.append("create_time >= ?")
            params.append(int(start_time))
        if end_time is not None:
            where.append("create_time <= ?")
            params.append(int(end_time))
        params.extend([min(int(limit or 100), 200), max(int(offset or 0), 0)])
        rows = self.conn.execute(
            f"SELECT * FROM messages WHERE {' AND '.join(where)} "
            "ORDER BY create_time ASC, sort_seq ASC, id ASC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def get_file_record(self, session_wxid: str, msg_uid: str) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM messages WHERE session_wxid=? AND msg_uid=?",
            (session_wxid, msg_uid),
        ).fetchone()
        return dict(r) if r else None

    def get_stats(self) -> dict:
        sess_cnt = self.conn.execute("SELECT COUNT(*) FROM sessions WHERE msg_count > 0").fetchone()[0]
        msg_cnt = self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        tier_rows = self.conn.execute(
            "SELECT tier, COUNT(*) AS cnt FROM sessions WHERE msg_count > 0 GROUP BY tier"
        ).fetchall()
        return {
            "sessions": int(sess_cnt),
            "messages": int(msg_cnt),
            "tiers": {r["tier"]: int(r["cnt"]) for r in tier_rows},
        }
