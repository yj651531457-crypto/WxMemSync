# -*- coding: utf-8 -*-
"""WeChat SILK voice export (.mp3) and local Qwen3-ASR transcription."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import urllib.error
import urllib.request
import uuid

from .archive_db import ArchiveDB, month_key_of

DEFAULT_ASR_URL = "http://127.0.0.1:8000/v1/audio/transcriptions"
DEFAULT_ASR_ENV = Path(r"D:\OpenMausBot\qwen3-asr\.env")


def load_asr_config() -> tuple[str, str]:
    """Return (api_url, api_key) from env or D:\\OpenMausBot\\qwen3-asr\\.env."""
    url = os.environ.get("ASR_API_URL", DEFAULT_ASR_URL).strip() or DEFAULT_ASR_URL
    key = os.environ.get("ASR_API_KEY", "").strip()
    if not key and DEFAULT_ASR_ENV.is_file():
        for raw in DEFAULT_ASR_ENV.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("ASR_API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    return url, key


def is_asr_healthy(api_url: str, timeout: float = 1.5) -> bool:
    base = api_url.rsplit("/v1/", 1)[0] if "/v1/" in api_url else api_url.rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            return bool(data.get("loaded", True))
    except Exception:
        return False


def silk_to_mp3(silk_bytes: bytes, mp3_path: str) -> bool:
    """Decode WeChat SILK bytes to 24kHz WAV via pysilk and encode to MP3 via ffmpeg."""
    if not silk_bytes:
        return False
    import pysilk

    wav_bytes = pysilk.decode(silk_bytes, to_wav=True, sample_rate=24000)
    if not wav_bytes:
        return False
    os.makedirs(os.path.dirname(mp3_path), exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-codec:a",
            "libmp3lame",
            "-q:a",
            "4",
            mp3_path,
        ],
        input=wav_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return proc.returncode == 0 and os.path.isfile(mp3_path) and os.path.getsize(mp3_path) > 0


def transcribe_audio_file(file_path: str, api_url: str, api_key: str, timeout: float = 120.0) -> str:
    """POST audio file to OpenAI-compatible /v1/audio/transcriptions endpoint."""
    boundary = f"----WxMemSyncASR{uuid.uuid4().hex}"
    filename = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        audio_bytes = f.read()

    parts: list[bytes] = []
    for name, value in (("model", "Qwen/Qwen3-ASR-1.7B"), ("language", "Chinese")):
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: audio/mpeg\r\n\r\n"
        ).encode("utf-8")
        + audio_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        api_url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return (data.get("text") or "").strip()


def _find_media_dbs(decrypt_dir: str) -> list[str]:
    if not decrypt_dir or not os.path.isdir(decrypt_dir):
        return []
    out: list[str] = []
    for root, _dirs, files in os.walk(decrypt_dir):
        for fname in sorted(files):
            low = fname.lower()
            if low.startswith("media") and low.endswith(".db"):
                out.append(os.path.join(root, fname))
    return out


def _fetch_voice_blob(media_conns: list[sqlite3.Connection], server_id: int) -> bytes | None:
    if not server_id:
        return None
    for conn in media_conns:
        try:
            row = conn.execute(
                "SELECT voice_data FROM VoiceInfo WHERE svr_id = ? LIMIT 1",
                (int(server_id),),
            ).fetchone()
            if row and row[0]:
                return bytes(row[0])
        except sqlite3.Error:
            continue
    return None


class VoiceTranscriber:
    """Incremental primary-tier voice exporter & transcriber."""

    def __init__(self, decrypt_dir: str, media_root: str, db: ArchiveDB, logger=None):
        self.decrypt_dir = decrypt_dir
        self.voice_dir = os.path.join(media_root, "voice")
        self.db = db
        self.logger = logger

    def process_pending(self, limit: int = 20) -> dict:
        stats = {"exported": 0, "transcribed": 0, "skipped_no_blob": 0, "errors": 0}
        dirty_months: set[tuple[str, str]] = set()

        media_dbs = _find_media_dbs(self.decrypt_dir)
        if not media_dbs:
            return {"stats": stats, "dirty_months": dirty_months}

        rows = self.db.conn.execute(
            """
            SELECT m.id, m.session_wxid, m.server_id, m.create_time
            FROM messages m
            JOIN sessions s ON s.session_wxid = m.session_wxid
            WHERE s.tier = 'primary'
              AND m.kind = 'voice'
              AND m.transcript IS NULL
              AND m.server_id IS NOT NULL
              AND m.server_id != 0
            ORDER BY m.create_time DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        if not rows:
            return {"stats": stats, "dirty_months": dirty_months}

        api_url, api_key = load_asr_config()
        asr_ready = bool(api_key) and is_asr_healthy(api_url)

        media_conns: list[sqlite3.Connection] = []
        try:
            for p in media_dbs:
                try:
                    media_conns.append(sqlite3.connect(f"file:{p}?mode=ro", uri=True))
                except sqlite3.Error:
                    continue

            for r in rows:
                msg_id = r["id"]
                sid = r["session_wxid"]
                svr_id = r["server_id"]
                ctime = r["create_time"]
                mp3_path = os.path.join(self.voice_dir, f"voice_{svr_id}.mp3")

                if not os.path.isfile(mp3_path):
                    blob = _fetch_voice_blob(media_conns, svr_id)
                    if not blob:
                        stats["skipped_no_blob"] += 1
                        continue
                    try:
                        if silk_to_mp3(blob, mp3_path):
                            stats["exported"] += 1
                        else:
                            stats["errors"] += 1
                            continue
                    except Exception as exc:
                        stats["errors"] += 1
                        if self.logger:
                            self.logger.warning("SILK decode failed (svr_id=%s): %s", svr_id, exc)
                        continue

                if not asr_ready:
                    continue

                try:
                    text = transcribe_audio_file(mp3_path, api_url, api_key)
                    if text:
                        self.db.conn.execute(
                            "UPDATE messages SET transcript = ? WHERE id = ?",
                            (text, msg_id),
                        )
                        stats["transcribed"] += 1
                        dirty_months.add((sid, month_key_of(ctime)))
                except (urllib.error.URLError, TimeoutError, Exception) as exc:
                    stats["errors"] += 1
                    if self.logger:
                        self.logger.warning("ASR failed (svr_id=%s): %s", svr_id, exc)

            if stats["transcribed"] > 0:
                self.db.conn.commit()
        finally:
            for c in media_conns:
                try:
                    c.close()
                except Exception:
                    pass

        return {"stats": stats, "dirty_months": dirty_months}
