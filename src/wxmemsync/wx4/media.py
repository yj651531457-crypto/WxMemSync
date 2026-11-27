# -*- coding: utf-8 -*-
"""媒体附件导出：图片(.dat) / 语音(silk) / 视频 / 文件。

图片（`msg/attach/<md5(会话)>/<年月>/Img/*.dat`）在微信 4.x 里是加密的：

    V1  头 `07 08 56 31 08 07`，AES-128-ECB，密钥固定 = md5("0")[:16]
    V2  头 `07 08 56 32 08 07`，AES-128-ECB，密钥按账号固定，可由 kvcomm
        `key_<code>_*.statistic` 的文件名派生：md5("<code><wxid>")[:16]；
        XOR 键 = code & 0xFF（也可从段尾 EOI/IEND 反推）
    旧  单字节 XOR

结构：`[6B 头][4B aes_size LE][4B xor_size LE][1B 异或键][AES 密文][明文段][XOR 段]`
（4.x V2 的“明文段”是 16 字节固定标识块，不属于图像数据，解码时丢弃）

**关于 V2**：密钥按账号固定，可由本机 kvcomm 缓存离线派生（见上），
`wx4_img_key.txt` 里存 16 字节 ASCII 或 32 位 hex 即可。

**关于 wxgf**：解出后若是 `wxgf` 容器（微信自有 HEVC 单帧/多帧），
`decode_dat()` 会调用随附的 `app/resources/ffmpeg.exe` 取最大一帧转成 JPEG；
ffmpeg 缺失或转码失败时返回 None，按“无法解密”跳过，避免落盘不可读文件。

语音（SILK）、视频（mp4）、文件（docx/xlsx/pdf…）都不加密，直接导出。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import glob
import hashlib
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field

from Cryptodome.Cipher import AES

SIG_V1 = bytes.fromhex("070856310807")
SIG_V2 = bytes.fromhex("070856320807")
V1_KEY = hashlib.md5(b"0").hexdigest()[:16].encode()
# 微信 4.x V2 的 AES 段与 XOR 段之间固定有 16 字节标识块，不属于图像数据
V2_MID_MARKER = bytes.fromhex("59e115d59f8f5134136f1b29c5f2005b")

IMG_EXT = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG", ".png"), (b"GIF8", ".gif"),
           (b"RIFF", ".webp"), (b"BM", ".bmp"), (b"wxgf", ".wxgf"))

# wxgf 是微信自有的 HEVC 容器：自定义头 + 裸 Annex-B 码流；
# 部分文件含两帧（第 0 帧是纯色遮罩，末帧才是可见图）。用 ffmpeg 取最大的一帧。
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_WXGF_START_CODES = (b"\x00\x00\x00\x01", b"\x00\x00\x01")

kernel32 = ctypes.windll.kernel32
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
READABLE = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}


class _MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_uint64), ("AllocationBase", ctypes.c_uint64),
                ("AllocationProtect", wt.DWORD), ("_p1", wt.DWORD),
                ("RegionSize", ctypes.c_uint64), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("_p2", wt.DWORD)]


# ---------------------------------------------------------------------------
# dat 解码
# ---------------------------------------------------------------------------
def sniff_ext(data: bytes) -> str:
    for magic, ext in IMG_EXT:
        if data.startswith(magic):
            return ext
    return ".bin"


def _pkcs7_strip(data: bytes) -> bytes:
    if data and 1 <= data[-1] <= 16 and data[-data[-1]:] == bytes([data[-1]]) * data[-1]:
        return data[:-data[-1]]
    return data


def dat_layout(data: bytes):
    """返回 (aes_ct, mid, xor_ct, xor_key_hint)；不符合结构返回 None。"""
    if len(data) < 15:
        return None
    aes_size, xor_size = struct.unpack_from("<LL", data, 6)
    if aes_size <= 0 or aes_size > len(data):
        return None
    aligned = ((aes_size + 15) // 16) * 16
    start = 15
    end = start + aligned
    if end > len(data):
        return None
    xor_start = len(data) - xor_size if xor_size else len(data)
    if xor_start < end:
        return None
    return data[start:end], data[end:xor_start], data[xor_start:], data[14]


def _v2_xor_key(xor_ct: bytes, hint: int) -> int:
    """V2 的 XOR 键：优先从尾部 EOI(JPEG) / IEND(PNG) 反推，失败才退回文件头提示。"""
    if len(xor_ct) >= 2:
        k = xor_ct[-2] ^ 0xFF
        if k == (xor_ct[-1] ^ 0xD9):
            return k
    if len(xor_ct) >= 12:  # PNG IEND 块: 00 00 00 00 49 45 4E 44 AE 42 60 82
        k = xor_ct[-1] ^ 0x82
        if ((xor_ct[-2] ^ k) == 0x60 and (xor_ct[-3] ^ k) == 0x42
                and (xor_ct[-4] ^ k) == 0xAE):
            return k
    return hint


_V2_XOR_CACHE: dict[bytes, int] = {}
_KVCOMM_SCAN: list[tuple[list[int], list[str]]] | None = None


def _kvcomm_sources():
    """kvcomm 里的 (code 列表, wxid 候选) —— 用于反推账号级 XOR 键，只扫一次。"""
    global _KVCOMM_SCAN
    if _KVCOMM_SCAN is not None:
        return _KVCOMM_SCAN
    codes: set[int] = set()
    wxids: list[str] = []
    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    base = os.path.join(appdata, "Tencent", "xwechat")
    dirs = [os.path.join(base, "net", "kvcomm"), os.path.join(base, "ilink", "kvcomm"),
            os.path.join(base, "roam", "ilink", "kvcomm")]
    for pat in ("net*", os.path.join("radium", "ilink", "*")):
        dirs.extend(p for p in glob.glob(os.path.join(base, pat)) if os.path.isdir(p))
        dirs.extend(glob.glob(os.path.join(base, pat, "kvcomm")))
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if not n.startswith("key_"):
                continue
            head = n[4:].split("_")[0]
            if head.isdigit():
                codes.add(int(head))
    acc_root = os.path.join(home, "Documents", "xwechat_files")
    if os.path.isdir(acc_root):
        for leaf in os.listdir(acc_root):
            if not os.path.isdir(os.path.join(acc_root, leaf)):
                continue
            wxids.append(leaf)
            if leaf.startswith("wxid_"):
                head = leaf[5:].split("_")[0]
                if head:
                    wxids.append("wxid_" + head)
    _KVCOMM_SCAN = (sorted(codes), wxids)
    return _KVCOMM_SCAN


def _v2_xor_from_kvcomm(aes_key: bytes) -> int | None:
    """md5("<code><wxid>")[:16] == aes_key 时，XOR 键就是 code & 0xFF。"""
    if aes_key in _V2_XOR_CACHE:
        return _V2_XOR_CACHE[aes_key]
    codes, wxids = _kvcomm_sources()
    found = None
    for wxid in wxids:
        for code in codes:
            if hashlib.md5(("%d%s" % (code, wxid)).encode()).hexdigest()[:16].encode() != aes_key:
                continue
            found = code & 0xFF
            break
        if found is not None:
            break
    if found is not None:
        _V2_XOR_CACHE[aes_key] = found
    return found


def _ffmpeg_path() -> str | None:
    env_ff = os.environ.get("WXMEM_FFMPEG_PATH")
    if env_ff and os.path.isfile(env_ff):
        return env_ff
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.path.join(root, "runtime", "ffmpeg.exe"),
        os.path.join(os.path.dirname(os.path.dirname(root)), "runtime", "ffmpeg.exe"),
        os.path.join(root, "app", "resources", "ffmpeg.exe"),
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    found = shutil.which("ffmpeg")
    if found:
        return found
    legacy = r"C:\Users\Administrator\WorkBuddy\2026-11-18-14-57-08\WeChatMsg-4x\app\resources\ffmpeg.exe"
    return legacy if os.path.isfile(legacy) else None


def _wxgf_hevc(data: bytes) -> bytes | None:
    """跳过自定义头与杂数据，从第一个 VPS/SPS/PPS 开始切出裸 HEVC 码流。"""
    n = len(data)
    i = 4
    while i < n - 4:
        if data[i:i + 4] == b"\x00\x00\x00\x01":
            t = (data[i + 4] >> 1) & 0x3F if i + 4 < n else -1
            if t in (32, 33, 34):
                return data[i:]
            i += 4
        elif data[i:i + 3] == b"\x00\x00\x01":
            if ((data[i + 3] >> 1) & 0x3F) in (32, 33, 34):
                return data[i:]
            i += 3
        else:
            i += 1
    return None


def _split_jpeg(blob: bytes) -> list[bytes]:
    out, pos = [], 0
    while True:
        s = blob.find(b"\xff\xd8\xff", pos)
        if s < 0:
            break
        e = blob.find(b"\xff\xd9", s)
        if e < 0:
            break
        out.append(blob[s:e + 2])
        pos = e + 2
    return out


def decode_wxgf(data: bytes) -> bytes | None:
    """wxgf -> JPEG；取解出的最大一帧（跳过纯色遮罩帧），失败返回 None。"""
    ff = _ffmpeg_path()
    hevc = _wxgf_hevc(data)
    if not ff or not hevc:
        return None
    try:
        p = subprocess.run(
            [ff, "-hide_banner", "-loglevel", "quiet", "-threads", "1",
             "-f", "hevc", "-i", "pipe:0", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
            input=hevc, capture_output=True, timeout=60,
            creationflags=CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS)
    except (OSError, subprocess.SubprocessError):
        return None
    frames = _split_jpeg(p.stdout or b"")
    return max(frames, key=len) if frames else None


def decode_dat(data: bytes, aes_key: bytes | None = None,
               xor_key: int | None = None) -> bytes | None:
    """解出一个 .dat；失败返回 None（V2 没密钥时会返回 None）。"""
    sig = data[:6]
    if sig == SIG_V1:
        key = V1_KEY
    elif sig == SIG_V2:
        key = aes_key
        if not key:
            return None
    else:
        for k in range(256):
            head = bytes(b ^ k for b in data[:4])
            if sniff_ext(head) != ".bin":
                return bytes(b ^ k for b in data)
        return None
    lay = dat_layout(data)
    if not lay:
        return None
    aes_ct, mid, xor_ct, hint = lay
    try:
        pt = _pkcs7_strip(AES.new(key, AES.MODE_ECB).decrypt(aes_ct))
    except ValueError:
        return None
    if sig == SIG_V2:
        # 4.x V2：中间的 16 字节是固定标识块；XOR 键从段尾反推
        mid = b""
        if xor_key is not None:
            xk = xor_key
        else:
            k = _v2_xor_from_kvcomm(aes_key)
            if k is not None:
                # kvcomm 派生值已用 AES 密钥反查校验过，最可靠
                xk = k
            elif pt[:4] == b"wxgf":
                xk = hint
            else:
                xk = _v2_xor_key(xor_ct, hint)
    else:
        xk = xor_key if xor_key is not None else hint
    out = pt + mid + bytes(b ^ (xk & 0xFF) for b in xor_ct)
    # 用最后一个 EOI：EXIF 缩略图里也会出现 FFD9，截断到第一个会让主图残缺
    i = out.rfind(b"\xff\xd9")
    if out.startswith(b"\xff\xd8") and i > 0:
        out = out[:i + 2]
    i = out.rfind(b"IEND")
    if out.startswith(b"\x89PNG") and i > 0:
        out = out[:i + 8] if i + 8 <= len(out) else out[:i + 4]
    if out[:4] == b"wxgf":
        out = decode_wxgf(out)
    return out


# ---------------------------------------------------------------------------
# 可选：从内存里找 V2 密钥（慢，且需要该图片最近被渲染过）
# ---------------------------------------------------------------------------
def _regions(h):
    out, addr, mbi = [], 0, _MBI()
    while addr < 0x7FFF_FFFF_FFFF:
        if kernel32.VirtualQueryEx(h, ctypes.c_uint64(addr), ctypes.byref(mbi),
                                   ctypes.sizeof(mbi)) == 0:
            break
        if (mbi.State == MEM_COMMIT and mbi.Protect in READABLE
                and 0 < mbi.RegionSize < 500 * 1024 * 1024):
            out.append((mbi.BaseAddress, mbi.RegionSize))
        nxt = mbi.BaseAddress + mbi.RegionSize
        if nxt <= addr:
            break
        addr = nxt
    return out


def _read(h, addr, size):
    buf = ctypes.create_string_buffer(size)
    n = ctypes.c_size_t(0)
    if kernel32.ReadProcessMemory(h, ctypes.c_uint64(addr), buf, size, ctypes.byref(n)):
        return buf.raw[: n.value]
    return None


def find_dat_aes_key(sample_path: str, pids=None, progress=None):
    """用样本 .dat 在微信内存里搜索 V2 的 AES 密钥。

    判据：候选密钥必须是 16 字节可打印 ASCII，且用它解出的第一段密文，
    前缀要与其后紧跟的**明文段**一致。
    """
    progress = progress or (lambda m: None)
    with open(sample_path, "rb") as f:
        data = f.read()
    if data[:6] != SIG_V2:
        progress("样本不是 V2 格式")
        return None
    lay = dat_layout(data)
    if not lay:
        return None
    aes_ct, mid, _xor, _hint = lay
    if len(mid) < 16:
        progress("样本没有内嵌明文段，无法校验候选密钥（试试 _t.dat）")
        return None
    expect = mid[:16]

    if pids is None:
        from .key import find_weixin_processes
        pids = [p["pid"] for p in find_weixin_processes()]
    for pid in pids:
        h = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            for base, size in _regions(h):
                buf = _read(h, base, size)
                if not buf or len(buf) < 64:
                    continue
                # 只按 16 字节对齐滑动，并先做可打印判断，避免大量无效 AES
                for i in range(0, len(buf) - 16 + 1, 16):
                    cand = buf[i:i + 16]
                    if not all(0x20 <= b < 0x7F for b in cand):
                        continue
                    try:
                        out = AES.new(cand, AES.MODE_ECB).decrypt(aes_ct[:16])
                    except ValueError:
                        continue
                    if out[:len(expect)] == expect:
                        progress("找到图片密钥 %r (PID=%d @0x%X)" % (cand, pid, base + i))
                        return cand
        finally:
            kernel32.CloseHandle(h)
    progress("未在内存中找到图片 AES 密钥")
    return None


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
@dataclass
class MediaStats:
    images: int = 0
    images_raw: int = 0
    voices: int = 0
    videos: int = 0
    files: int = 0
    extras: list = field(default_factory=list)


def export_voice(data, msgs, out_dir: str, progress=None) -> int:
    """导出语音为 .silk（SILK 格式，可用 silk-v3-decoder 转 mp3）。"""
    progress = progress or (lambda m: None)
    n = 0
    os.makedirs(out_dir, exist_ok=True)
    for m in msgs:
        if m["type"] != 34 or not m["server_id"]:
            continue
        blob = data.voice_blob(m["session"], m["server_id"])
        if not blob:
            continue
        stamp = m["time_str"].replace(":", "").replace("-", "").replace(" ", "_")
        path = os.path.join(out_dir, "voice_%s_%s.silk" % (stamp, m["server_id"]))
        with open(path, "wb") as f:
            f.write(blob)
        m["extra"]["voice_file"] = path
        n += 1
    if n:
        progress("语音 %d 条 -> %s" % (n, out_dir))
    return n


def _session_attach_index(attach_dir: str) -> dict:
    idx = {}
    if not attach_dir or not os.path.isdir(attach_dir):
        return idx
    for root, _dirs, files in os.walk(attach_dir):
        for f in files:
            if f.endswith(".dat"):
                idx.setdefault(os.path.splitext(f)[0], os.path.join(root, f))
    return idx


def export_images(data, session: str, msgs, out_dir: str,
                  aes_key: bytes | None = None, copy_dat: bool = True,
                  progress=None) -> int:
    """按消息里的 md5 把图片找出来；V1 自动解密，V2 视 copy_dat 决定是否原样复制。"""
    progress = progress or (lambda m: None)
    attach_dir = data.attach_dir(session)
    if not attach_dir:
        return 0
    index = _session_attach_index(attach_dir)
    if not index:
        return 0
    os.makedirs(out_dir, exist_ok=True)
    n = 0
    for m in msgs:
        if m["type"] != 3:
            continue
        md5s = re.findall(r"\b[0-9a-f]{32}\b", m.get("content") or "")
        md5s += re.findall(r"\b[0-9a-f]{32}\b", m.get("packed_hex") or "")
        for md5 in dict.fromkeys(md5s):
            src = (index.get(md5) or index.get(md5 + "_h") or index.get(md5 + "_t"))
            if not src:
                continue
            with open(src, "rb") as f:
                raw = f.read()
            out = decode_dat(raw, aes_key, None)
            stamp = m["time_str"].replace(":", "").replace("-", "").replace(" ", "_")
            if out is not None:
                dst = os.path.join(out_dir, "img_%s_%s%s" % (stamp, md5[:8], sniff_ext(out)))
                with open(dst, "wb") as f:
                    f.write(out)
            elif copy_dat:
                dst = os.path.join(out_dir, "%s.dat" % md5)
                if not os.path.exists(dst):
                    shutil.copy2(src, dst)
            else:
                continue
            m["extra"].setdefault("images", []).append(dst)
            n += 1
            break
    if n:
        progress("图片 %d 张 -> %s" % (n, out_dir))
    return n


def copy_plain_media(data, out_dir: str, progress=None) -> tuple:
    """视频/文件在 msg/video、msg/file 下是明文，整体复制。"""
    progress = progress or (lambda m: None)
    nv = nf = 0
    for sub in ("video", "file"):
        base = os.path.join(data.msg_dir(), sub)
        if not os.path.isdir(base):
            continue
        dst_dir = os.path.join(out_dir, sub)
        for root, _dirs, files in os.walk(base):
            for f in files:
                src = os.path.join(root, f)
                dst = os.path.join(dst_dir, os.path.relpath(src, base))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    continue
                if sub == "video":
                    nv += 1
                else:
                    nf += 1
    if nv or nf:
        progress("视频 %d 个、文件 %d 个 -> %s" % (nv, nf, out_dir))
    return nv, nf


def export_session_media(data, session: str, msgs, out_root: str,
                         aes_key=None, copy_dat=True, progress=None) -> MediaStats:
    """导出某个会话的全部媒体，返回统计。"""
    progress = progress or (lambda m: None)
    os.makedirs(out_root, exist_ok=True)
    st = MediaStats()
    st.images = export_images(data, session, msgs, os.path.join(out_root, "image"),
                              aes_key=aes_key, copy_dat=copy_dat, progress=progress)
    st.voices = export_voice(data, msgs, os.path.join(out_root, "voice"), progress=progress)
    return st
