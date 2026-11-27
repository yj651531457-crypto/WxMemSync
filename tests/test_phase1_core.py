# -*- coding: utf-8 -*-
"""Comprehensive Phase 1 verification tests for WxMemSync core engine."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import struct
import time

from Cryptodome.Cipher import AES
from PIL import Image
import pytest

from wxmemsync.core.archive_db import ArchiveDB
from wxmemsync.core.config import (
    AccountMismatchError,
    BootstrapConfig,
    PathCircuitBreakerError,
    SharedRules,
    VaultMeta,
    ensure_stignore,
)
from wxmemsync.core.decryptor import (
    db_dual_signature,
    discover_essential_dbs,
    incremental_decrypt,
    is_essential_db,
)
from wxmemsync.core.events import SegmentReader, SegmentWriter
from wxmemsync.core.extractor import Wx4IncrementalExtractor
from wxmemsync.core.media_mgr import MediaManager
from wxmemsync.core.pipeline import SyncEngine
from wxmemsync.core.renderer import MarkdownRenderer
from wxmemsync.core.utils import clear_readonly, is_readonly
from wxmemsync.wx4 import common as wx4_common
from wxmemsync.wx4 import media as wx4_media


# ---------------------------------------------------------------------------
# Helpers for synthetic WeChat 4.x DBs & encrypted .dat images
# ---------------------------------------------------------------------------
def _make_plaintext_msg_db(db_path: str, session_wxid: str, rows: list[tuple]) -> None:
    """Create a WeChat 4.x compatible decrypted message_0.db."""
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    tbl = "Msg_" + hashlib.md5(session_wxid.encode("utf-8")).hexdigest()
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS Name2Id (user_name TEXT)")
        senders = sorted({r[4] for r in rows if r[4]})
        sender_id_map = {}
        for idx, s in enumerate(senders, 1):
            con.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (?, ?)", (idx, s))
            sender_id_map[s] = idx
        con.execute(
            f'CREATE TABLE IF NOT EXISTS "{tbl}" ('
            "local_id INTEGER PRIMARY KEY, "
            "server_id INTEGER, "
            "local_type INTEGER, "
            "sort_seq INTEGER, "
            "real_sender_id INTEGER, "
            "create_time INTEGER, "
            "message_content TEXT, "
            "compress_content TEXT, "
            "packed_info_data BLOB)"
        )
        for local_id, server_id, local_type, sort_seq, sender, ctime, content, packed in rows:
            con.execute(
                f'INSERT INTO "{tbl}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    local_id,
                    server_id,
                    local_type,
                    sort_seq,
                    sender_id_map.get(sender, 0),
                    ctime,
                    content,
                    None,
                    packed,
                ),
            )
    con.close()


def _make_contact_db(db_path: str, contacts: list[tuple[str, str, str]]) -> None:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    with con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS contact ("
            "id INTEGER PRIMARY KEY, username TEXT, alias TEXT, remark TEXT, nick_name TEXT)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS chat_room (id INTEGER PRIMARY KEY, username TEXT)"
        )
        con.execute(
            "CREATE TABLE IF NOT EXISTS chatroom_member (room_id INTEGER, member_id INTEGER)"
        )
        for idx, (u, remark, nick) in enumerate(contacts, 1):
            con.execute(
                "INSERT INTO contact(id, username, alias, remark, nick_name) VALUES (?, ?, '', ?, ?)",
                (idx, u, remark, nick),
            )
    con.close()


def _make_v1_dat(img_bytes: bytes) -> bytes:
    """Encrypt raw JPEG/PNG bytes into WeChat 4.x V1 .dat format."""
    pad_len = 16 - (len(img_bytes) % 16)
    padded = img_bytes + bytes([pad_len]) * pad_len
    aes_ct = AES.new(wx4_media.V1_KEY, AES.MODE_ECB).encrypt(padded)
    header = wx4_media.SIG_V1 + struct.pack("<LL", len(img_bytes), 0) + b"\x00"
    return header + aes_ct


def _make_png_bytes(width: int, height: int, noisy: bool = False) -> bytes:
    buf = io.BytesIO()
    if noisy:
        im = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        im = Image.new("RGB", (width, height), color=(12, 120, 200))
    im.save(buf, format="PNG")
    return buf.getvalue()


def _clear_readonly_tree(root: str) -> None:
    if not os.path.exists(root):
        return
    for r, _d, fs in os.walk(root):
        for f in fs:
            clear_readonly(os.path.join(r, f))


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def test_dual_signature_detects_wal_and_whitelist(tmp_path):
    assert is_essential_db("contact/contact.db")
    assert is_essential_db("session/session.db")
    assert is_essential_db("message/message_0.db")
    assert is_essential_db("message/message_resource.db")
    assert not is_essential_db("message/message_fts.db")
    assert not is_essential_db("contact/contact_fts.db")
    assert not is_essential_db("head_image/head_image.db")
    assert not is_essential_db("sns/sns.db")
    assert not is_essential_db("message/biz_message_0.db")
    assert not is_essential_db("media/media_0.db", include_media_dbs=False)
    assert is_essential_db("media/media_0.db", include_media_dbs=True)

    storage = tmp_path / "db_storage"
    (storage / "message").mkdir(parents=True)
    (storage / "head_image").mkdir(parents=True)
    db_file = storage / "message" / "message_0.db"
    db_file.write_bytes(b"A" * wx4_common.PAGE_SZ)
    (storage / "message" / "message_fts.db").write_bytes(b"B" * wx4_common.PAGE_SZ)
    (storage / "head_image" / "head_image.db").write_bytes(b"C" * wx4_common.PAGE_SZ)

    discovered = discover_essential_dbs(str(storage))
    assert discovered == [os.path.join("message", "message_0.db")]

    sig1 = db_dual_signature(str(db_file))
    wal_file = storage / "message" / "message_0.db-wal"
    wal_file.write_bytes(b"WAL_DATA_FRAME")
    sig2 = db_dual_signature(str(db_file))
    assert sig2 != sig1
    assert sig2[0:2] == sig1[0:2]  # main .db unchanged, only -wal changed!

    # Missing key detection
    report = incremental_decrypt(
        str(storage), str(tmp_path / "dec"), str(tmp_path / "missing_keys.json"), {}
    )
    assert report.key_refresh_needed is True
    assert os.path.join("message", "message_0.db") in report.missing_key_dbs


def test_local_id_watermark_captures_backfilled_old_messages(tmp_path):
    dec = tmp_path / "dec"
    owner = "wxid_owner"
    peer = "wxid_friend1"
    _make_contact_db(str(dec / "contact" / "contact.db"), [(peer, "张三", "Alex")])

    # Batch 1: recent message from 2026
    _make_plaintext_msg_db(
        str(dec / "message" / "message_0.db"),
        peer,
        [(10, 1001, 1, 100, peer, 1795852800, "2026最新消息", b"")],
    )
    rules = SharedRules()
    wm = {"last_sync_ts": 1795852800}
    with Wx4IncrementalExtractor(str(dec), owner, "PC-A") as ext:
        evs1 = ext.extract_incremental(wm, rules, now_ts=1795852900)
    msgs1 = [e for e in evs1 if e["ev"] == "msg"]
    assert len(msgs1) == 1
    assert msgs1[0]["msg_uid"] == "svr:1001"

    # Batch 2: phone migration backfills old 2022 messages with higher local_id (11, 12)
    con = sqlite3.connect(str(dec / "message" / "message_0.db"))
    tbl = "Msg_" + hashlib.md5(peer.encode()).hexdigest()
    with con:
        con.execute(
            f'INSERT INTO "{tbl}" VALUES (11, 501, 1, 50, 1, 1650000000, "2022补迁历史消息A", NULL, NULL)'
        )
        con.execute(
            f'INSERT INTO "{tbl}" VALUES (12, 502, 1, 51, 1, 1650000060, "2022补迁历史消息B", NULL, NULL)'
        )
    con.close()

    with Wx4IncrementalExtractor(str(dec), owner, "PC-A") as ext:
        evs2 = ext.extract_incremental(wm, rules, now_ts=1795853000)
    msgs2 = [e for e in evs2 if e["ev"] == "msg"]
    assert [m["text"] for m in msgs2] == ["2022补迁历史消息A", "2022补迁历史消息B"]

    # Batch 3: table rebuild resets max local_id below watermark -> auto full scan
    os.remove(str(dec / "message" / "message_0.db"))
    _make_plaintext_msg_db(
        str(dec / "message" / "message_0.db"),
        peer,
        [(1, 2001, 1, 200, peer, 1795853100, "重建后首条消息", b"")],
    )
    with Wx4IncrementalExtractor(str(dec), owner, "PC-A") as ext:
        evs3 = ext.extract_incremental(wm, rules, now_ts=1795853200)
    msgs3 = [e for e in evs3 if e["ev"] == "msg"]
    assert len(msgs3) == 1
    assert msgs3[0]["text"] == "重建后首条消息"


def test_recall_detection_both_modes_preserves_text(tmp_path):
    dec = tmp_path / "dec"
    owner = "wxid_owner"
    peer = "wxid_friend1"
    _make_contact_db(str(dec / "contact" / "contact.db"), [(peer, "张三", "Alex")])
    _make_plaintext_msg_db(
        str(dec / "message" / "message_0.db"),
        peer,
        [
            (1, 3001, 1, 10, peer, 1795852800, "重要密码: Alpha-99", b""),
            (2, 3002, 1, 20, owner, 1795852810, "千万别删的原话", b""),
        ],
    )
    rules = SharedRules()
    wm = {"last_sync_ts": 1795852800}
    db = ArchiveDB(str(tmp_path / "archive.db"))
    try:
        with Wx4IncrementalExtractor(str(dec), owner, "PC-A") as ext:
            evs1 = ext.extract_incremental(wm, rules, now_ts=1795852820)
        db.ingest_events(evs1, rules, owner)

        # Simulate: row 1 mutated in-place to 10000 recall; row 3 inserted as 10002 referencing 3002
        con = sqlite3.connect(str(dec / "message" / "message_0.db"))
        tbl = "Msg_" + hashlib.md5(peer.encode()).hexdigest()
        with con:
            con.execute(
                f'UPDATE "{tbl}" SET local_type=10000, message_content=? WHERE local_id=1',
                ("张三撤回了一条消息",),
            )
            con.execute(
                f'INSERT INTO "{tbl}" VALUES (3, 3003, 10002, 30, 1, 1795853500, ?, NULL, NULL)',
                (
                    '<sysmsg type="revokemsg"><revokemsg><newmsgid>3002</newmsgid>'
                    '<replacemsg>你撤回了一条消息</replacemsg></revokemsg></sysmsg>',
                ),
            )
        con.close()

        with Wx4IncrementalExtractor(str(dec), owner, "PC-A") as ext:
            evs2 = ext.extract_incremental(wm, rules, now_ts=1795853600)
        recalls = [e for e in evs2 if e["ev"] == "msg_recall"]
        assert {r["msg_uid"] for r in recalls} == {"svr:3001", "svr:3002"}

        dirty = db.ingest_events(evs2, rules, owner)
        assert len(dirty) >= 1
        msgs = db.get_month_messages(peer, "2026-11")
        by_uid = {m["msg_uid"]: m for m in msgs}
        assert by_uid["svr:3001"]["is_recalled"] == 1
        assert by_uid["svr:3001"]["text"] == "重要密码: Alpha-99"
        assert by_uid["svr:3002"]["is_recalled"] == 1
        assert by_uid["svr:3002"]["text"] == "千万别删的原话"
    finally:
        db.close()


def test_dual_pc_out_of_order_merge_byte_identical(tmp_path):
    events_root = tmp_path / "_wechat_events"
    rules = SharedRules()
    owner = "wxid_owner"
    peer = "wxid_peer"

    # PC-A writes Oct + early Nov, plus initial session_meta ("张三") at t=1000
    w_a = SegmentWriter(str(events_root), "PC-A")
    segs_a = w_a.write_events(
        [
            {
                "v": 2, "ev": "session_meta", "device_id": "PC-A",
                "session_wxid": peer, "display_name": "张三",
                "proposed_stable_dir": "张三", "is_group": 0, "observed_at": 1000,
            },
            {
                "v": 2, "ev": "msg", "device_id": "PC-A",
                "session_wxid": peer, "msg_uid": "svr:101", "server_id": 101,
                "create_time": 1791000000, "sort_seq": 1, "sender_wxid": peer,
                "sender_name": "张三", "canonical_sender_name": "张三",
                "is_sender": 0, "msg_type": 1, "kind": "text", "text": "十月历史消息",
            },
            {
                "v": 2, "ev": "msg", "device_id": "PC-A",
                "session_wxid": peer, "msg_uid": "svr:102", "server_id": 102,
                "create_time": 1794000000, "sort_seq": 2, "sender_wxid": owner,
                "sender_name": "我", "canonical_sender_name": "我",
                "is_sender": 1, "msg_type": 1, "kind": "text", "text": "十一月重叠消息",
            },
        ],
        now_ts=1794000010,
    )

    # PC-B writes renamed display ("张三-客户") at later t=2000 + new Nov message + overlap
    w_b = SegmentWriter(str(events_root), "PC-B")
    segs_b = w_b.write_events(
        [
            {
                "v": 2, "ev": "session_meta", "device_id": "PC-B",
                "session_wxid": peer, "display_name": "张三-客户",
                "proposed_stable_dir": "张三-客户", "is_group": 0, "observed_at": 2000,
            },
            {
                "v": 2, "ev": "msg", "device_id": "PC-B",
                "session_wxid": peer, "msg_uid": "svr:102", "server_id": 102,
                "create_time": 1794000000, "sort_seq": 2, "sender_wxid": owner,
                "sender_name": "我", "canonical_sender_name": "我",
                "is_sender": 1, "msg_type": 1, "kind": "text", "text": "十一月重叠消息",
            },
            {
                "v": 2, "ev": "msg", "device_id": "PC-B",
                "session_wxid": peer, "msg_uid": "svr:103", "server_id": 103,
                "create_time": 1794003600, "sort_seq": 3, "sender_wxid": peer,
                "sender_name": "张三-客户", "canonical_sender_name": "张三-客户",
                "is_sender": 0, "msg_type": 1, "kind": "text", "text": "备用机新发消息",
            },
        ],
        now_ts=1794003610,
    )
    assert len(segs_a) == 2 and len(segs_b) == 1

    # Consume on Machine 1 in order [A, B], and Machine 2 in reverse order [B, A]
    reader = SegmentReader(str(events_root))
    all_evs_ab, _ = reader.read_unconsumed(set())
    evs_a = [e for e in all_evs_ab if e["device_id"] == "PC-A"]
    evs_b = [e for e in all_evs_ab if e["device_id"] == "PC-B"]

    md_a = tmp_path / "md_a"
    md_b = tmp_path / "md_b"
    db_a = ArchiveDB(str(tmp_path / "a.db"))
    db_b = ArchiveDB(str(tmp_path / "b.db"))
    try:
        d_a = db_a.ingest_events(evs_a, rules, owner) | db_a.ingest_events(evs_b, rules, owner)
        d_b = db_b.ingest_events(evs_b, rules, owner) | db_b.ingest_events(evs_a, rules, owner)

        sess_a = db_a.get_session(peer)
        sess_b = db_b.get_session(peer)
        assert sess_a["stable_dir"] == "张三"
        assert sess_b["stable_dir"] == "张三"
        assert sess_a["display_name"] == "张三-客户"
        assert sess_b["display_name"] == "张三-客户"
        assert sess_a["msg_count"] == 3 and sess_b["msg_count"] == 3

        MarkdownRenderer(db_a, str(md_a), readonly=True).render(d_a)
        MarkdownRenderer(db_b, str(md_b), readonly=True).render(d_b)

        def collect_md(root):
            out = {}
            for r, _d, fs in os.walk(root):
                for f in fs:
                    if f.endswith(".md") and f != "_聊天索引.md":
                        full = os.path.join(r, f)
                        assert is_readonly(full)
                        rel = os.path.relpath(full, root).replace("\\", "/")
                        # Strip volatile synced_at line for exact content parity check
                        lines = [
                            ln for ln in open(full, encoding="utf-8").read().splitlines()
                            if not ln.startswith("synced_at:")
                        ]
                        out[rel] = "\n".join(lines)
            return out

        assert collect_md(md_a) == collect_md(md_b)
    finally:
        db_a.close()
        db_b.close()
        _clear_readonly_tree(str(md_a))
        _clear_readonly_tree(str(md_b))


def test_small_text_file_and_merged_forward_and_search(tmp_path):
    acc_dir = tmp_path / "acc"
    dec = tmp_path / "dec"
    owner = "wxid_owner"
    _make_contact_db(
        str(dec / "contact" / "contact.db"),
        [("wxid_boss", "李总", "BossLee"), ("12345@chatroom", "水群", "水群")],
    )

    # Place <=64KB .env file and >64KB .txt file in msg/file/2026-11/
    ts = 1795852800
    ym = time.strftime("%Y-%m", time.localtime(ts))
    fdir = acc_dir / "msg" / "file" / ym
    fdir.mkdir(parents=True)
    env_file = fdir / "prod.env"
    env_file.write_text("DB_PASSWORD=SecretPass8899\nHOST=10.0.0.5\n", encoding="utf-8")
    big_file = fdir / "huge.txt"
    big_file.write_text("A" * 70000, encoding="utf-8")

    env_xml = (
        '<msg><appmsg><title>prod.env</title><type>6</type>'
        f'<appattach><filename>prod.env</filename><totallen>{env_file.stat().st_size}</totallen></appattach>'
        '</appmsg></msg>'
    )
    big_xml = (
        '<msg><appmsg><title>huge.txt</title><type>6</type>'
        f'<appattach><filename>huge.txt</filename><totallen>{big_file.stat().st_size}</totallen></appattach>'
        '</appmsg></msg>'
    )
    fwd_xml = (
        '<msg><appmsg><title>群聊的聊天记录</title><type>19</type>'
        '<recorditem><![CDATA[<recordinfo><datalist>'
        '<dataitem datatype="1"><sourcename>李总</sourcename><sourcetime>10:00</sourcetime><datadesc>记得报销差旅</datadesc></dataitem>'
        '</datalist></recordinfo>]]></recorditem></appmsg></msg>'
    )

    # Put files in filehelper (protected primary) and water group (archive)
    _make_plaintext_msg_db(
        str(dec / "message" / "message_0.db"),
        "filehelper",
        [
            (1, 5001, 49, 1, owner, ts, env_xml, b""),
            (2, 5002, 49, 2, owner, ts + 2400, big_xml, b""),  # > 30 min gap triggers #### HH:MM
            (3, 5003, 49, 3, owner, ts + 2500, fwd_xml, b""),
        ],
    )
    _make_plaintext_msg_db(
        str(dec / "message" / "message_1.db"),
        "12345@chatroom",
        [(1, 6001, 1, 1, "wxid_boss", ts + 100, "水群里的报销通知", b"")],
    )

    rules = SharedRules()
    wm = {"last_sync_ts": ts}
    with Wx4IncrementalExtractor(str(dec), owner, "PC-A", account_dir=str(acc_dir)) as ext:
        evs = ext.extract_incremental(wm, rules, now_ts=ts + 2600)

    db = ArchiveDB(str(tmp_path / "archive.db"))
    try:
        dirty = db.ingest_events(evs, rules, owner)
        # filehelper is always primary even if someone tried to ignore it
        assert db.get_session("filehelper")["tier"] == "primary"
        assert db.get_session("12345@chatroom")["tier"] == "archive"

        # 3+ char FTS5 search hits .env file content
        hits_fts = db.search_messages("SecretPass8899", tier="primary")
        assert len(hits_fts) == 1
        assert hits_fts[0]["file_name"] == "prod.env"
        assert "SecretPass8899" in hits_fts[0]["file_content"]

        # <3 char Chinese short word fallback LIKE: default primary excludes water group
        hits_short_primary = db.search_messages("报销", tier="primary")
        assert len(hits_short_primary) == 1
        assert hits_short_primary[0]["session_wxid"] == "filehelper"
        assert "李总" in hits_short_primary[0]["text"]

        # tier='all' finds both filehelper and archive group
        hits_short_all = db.search_messages("报销", tier="all")
        assert len(hits_short_all) == 2

        # >64KB file does not populate file_content
        big_rec = db.get_file_record("filehelper", "svr:5002")
        assert big_rec is not None and big_rec["file_content"] is None
        assert big_rec["file_local_path"].endswith("huge.txt")

        # Render MD and check 30-min #### sectioning
        md_root = tmp_path / "md"
        MarkdownRenderer(db, str(md_root), readonly=False).render(dirty)
        fh_md = list((md_root / "私聊").rglob("*.md"))[0].read_text(encoding="utf-8")
        assert fh_md.count("#### ") >= 2
        assert "SecretPass8899" in fh_md
    finally:
        db.close()


def test_primary_media_filter_and_manual_orphan_cleanup(tmp_path):
    acc_dir = tmp_path / "acc"
    vault_root = tmp_path / "vault"
    media_root = vault_root / "微信聊天" / "_media"
    group_wxid = "9999@chatroom"
    dm_wxid = "wxid_dm"

    md5_tiny = "11111111111111111111111111111111"
    md5_grp_only = "22222222222222222222222222222222"
    md5_shared = "33333333333333333333333333333333"

    img_dir = acc_dir / "msg" / "attach" / "dummy" / "2026-11" / "Img"
    img_dir.mkdir(parents=True)
    (img_dir / f"{md5_tiny}.dat").write_bytes(_make_v1_dat(_make_png_bytes(64, 64, noisy=False)))
    (img_dir / f"{md5_grp_only}.dat").write_bytes(_make_v1_dat(_make_png_bytes(200, 200, noisy=True)))
    (img_dir / f"{md5_shared}.dat").write_bytes(_make_v1_dat(_make_png_bytes(200, 200, noisy=True)))

    rules = SharedRules(starred_groups=[group_wxid])
    db = ArchiveDB(str(tmp_path / "archive.db"))
    try:
        dirty = db.ingest_events(
            [
                {"v": 2, "ev": "session_meta", "device_id": "PC-A", "session_wxid": group_wxid, "display_name": "重要群", "proposed_stable_dir": "重要群", "is_group": 1, "observed_at": 1000},
                {"v": 2, "ev": "session_meta", "device_id": "PC-A", "session_wxid": dm_wxid, "display_name": "私聊好友", "proposed_stable_dir": "私聊好友", "is_group": 0, "observed_at": 1000},
                {"v": 2, "ev": "msg", "device_id": "PC-A", "session_wxid": group_wxid, "msg_uid": "svr:1", "server_id": 1, "create_time": 1795852800, "msg_type": 3, "kind": "image", "text": "[图片]", "media_md5s": [md5_tiny]},
                {"v": 2, "ev": "msg", "device_id": "PC-A", "session_wxid": group_wxid, "msg_uid": "svr:2", "server_id": 2, "create_time": 1795852810, "msg_type": 3, "kind": "image", "text": "[图片]", "media_md5s": [md5_grp_only]},
                {"v": 2, "ev": "msg", "device_id": "PC-A", "session_wxid": group_wxid, "msg_uid": "svr:3", "server_id": 3, "create_time": 1795852820, "msg_type": 3, "kind": "image", "text": "[图片]", "media_md5s": [md5_shared]},
                {"v": 2, "ev": "msg", "device_id": "PC-A", "session_wxid": dm_wxid, "msg_uid": "svr:4", "server_id": 4, "create_time": 1795852830, "msg_type": 3, "kind": "image", "text": "[图片]", "media_md5s": [md5_shared]},
            ],
            rules,
            "wxid_owner",
        )
        mgr = MediaManager(
            str(acc_dir), str(vault_root), str(media_root), None, rules.media_filter,
            str(tmp_path / "pending.jsonl"), db,
        )
        res = mgr.process_dirty_months(dirty)
        assert res["stats"]["filtered"] == 1
        assert res["stats"]["image_ok"] == 3
        assert not (media_root / "image" / f"{md5_tiny}.png").exists()
        assert (media_root / "image" / f"{md5_grp_only}.png").is_file()
        assert (media_root / "image" / f"{md5_shared}.png").is_file()

        # Unstar group -> reconcile_rules -> media files MUST NOT be auto-deleted!
        rules.starred_groups = []
        db.reconcile_rules(rules, "wxid_owner")
        assert (media_root / "image" / f"{md5_grp_only}.png").is_file()

        orphans = db.scan_orphan_media(str(media_root))
        assert [os.path.basename(o["full_path"]) for o in orphans] == [f"{md5_grp_only}.png"]

        cleaned = db.clean_orphan_media(str(media_root))
        assert cleaned["deleted_files"] == 1
        assert not (media_root / "image" / f"{md5_grp_only}.png").exists()
        # Shared image referenced by DM must remain intact
        assert (media_root / "image" / f"{md5_shared}.png").is_file()
    finally:
        db.close()


def test_account_lock_circuit_breaker_and_clone_guard(tmp_path):
    priv = tmp_path / "private"
    sync = tmp_path / "vault"
    priv.mkdir()
    sync.mkdir()
    boot_path = tmp_path / "local_bootstrap.json"

    # Overlapping paths rejected
    with pytest.raises(ValueError):
        BootstrapConfig("g1", "DEV-1", str(sync), str(sync), str(sync / "微信聊天")).validate_paths()

    # Circuit breaker triggers when vault_meta missing
    cfg = BootstrapConfig.load_or_init(str(boot_path), str(priv), str(sync))
    with pytest.raises(PathCircuitBreakerError):
        cfg.check_circuit_breaker()

    # MachineGuid change triggers clone guard -> new device_id
    raw = json.loads(boot_path.read_text(encoding="utf-8"))
    old_dev = raw["device_id"]
    raw["machine_guid_hash"] = "0" * 64
    boot_path.write_text(json.dumps(raw), encoding="utf-8")
    cfg_cloned = BootstrapConfig.load_or_init(str(boot_path), str(priv), str(sync))
    assert cfg_cloned.cloned_detected is True
    assert cfg_cloned.device_id != old_dev

    # Account lock rejects different wxid
    events_root = cfg_cloned.events_root()
    VaultMeta.init_or_verify(events_root, "wxid_primary", cfg_cloned.device_id)
    with pytest.raises(AccountMismatchError):
        VaultMeta.init_or_verify(events_root, "wxid_secondary", cfg_cloned.device_id)

    # .stignore automatically repaired preserving existing user lines
    (sync / ".stignore").write_text("// user rule\n*.bak\n", encoding="utf-8")
    added = ensure_stignore(str(sync), str(sync / "微信聊天"))
    assert len(added) == 4
    st_text = (sync / ".stignore").read_text(encoding="utf-8")
    assert "*.bak" in st_text and "微信聊天/私聊" in st_text


def test_index_wikilink_and_nested_fence_safety(tmp_path):
    """Regression: parenthesized group names use wikilinks and ``` inside .md files uses ~~~~."""
    rules = SharedRules()
    db = ArchiveDB(str(tmp_path / "archive.db"))
    try:
        dirty = db.ingest_events(
            [
                {
                    "v": 2, "ev": "session_meta", "device_id": "PC-A",
                    "session_wxid": "g1@chatroom", "display_name": "项目讨论 (3人) | 测试",
                    "proposed_stable_dir": "项目讨论 (3人) _ 测试", "is_group": 1, "observed_at": 1000,
                },
                {
                    "v": 2, "ev": "msg", "device_id": "PC-A",
                    "session_wxid": "g1@chatroom", "msg_uid": "svr:1", "server_id": 1,
                    "create_time": 1795852800, "msg_type": 49, "kind": "file",
                    "text": "[文件] notes.md", "file_name": "notes.md",
                    "file_content": "# Title\n```python\nprint('hi')\n```\n",
                },
            ],
            rules,
            "wxid_owner",
        )
        md_root = tmp_path / "md"
        MarkdownRenderer(db, str(md_root), readonly=False).render(dirty)

        idx_txt = (md_root / "_聊天索引.md").read_text(encoding="utf-8")
        assert "[[其他群聊/" in idx_txt and "|项目讨论 (3人) ｜ 测试]]" in idx_txt

        note_txt = list((md_root / "其他群聊").rglob("*.md"))[0].read_text(encoding="utf-8")
        assert "~~~~md" in note_txt and note_txt.count("~~~~") == 2
    finally:
        db.close()
