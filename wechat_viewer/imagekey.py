"""图片密钥：解密微信 4.x 的 .dat 图片。

V2 图片（文件头 07 08 56 32 08 07）需要一对密钥：
  * xor_key：单字节，尾部数据的异或键；
  * aes_key：16 字节 ASCII，文件头部的 AES-ECB 键。
获取顺序（任一通过真实图片校验即采用）：
  1. 本地推导：md5("<kvcomm code><wxid>")[:16]，xor = code & 0xFF；
  2. 内存扫描：在 Weixin.exe 可写内存里找 32 位字母数字串，取前 16 字节验证；
  3. 手动输入。
V1 图片使用固定 AES 键，V3（无文件头）仅需单字节 XOR，可由文件头魔数推出。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import sys
import time
from collections import Counter

from Crypto.Cipher import AES

V1_MAGIC = b"\x07\x08V1\x08\x07"
V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_FIXED_KEY = b"cfcd208495d565ef"
HEADER_LEN = 0x0F

_KVCOMM_FILE_RE = re.compile(r"^key_(\d+)_", re.IGNORECASE)
_SUFFIXED_WXID_RE = re.compile(r"^(wxid_[^_]+)(?:_.+)$", re.IGNORECASE)
_ASCII_RUN_RE = re.compile(rb"[A-Za-z0-9]+")
_UTF16_RUN_RE = re.compile(rb"(?:[A-Za-z0-9]\x00)+")

MAGICS = (
    (b"\xff\xd8\xff", "jpg"), (b"\x89PNG\r\n\x1a\n", "png"), (b"GIF87a", "gif"),
    (b"GIF89a", "gif"), (b"wxgf", "wxgf"), (b"WXGF", "wxgf"), (b"RIFF", "webp"),
    (b"\x00\x00\x00", "mp4"),
)


def log(msg: str = "") -> None:
    from . import jobs

    jobs.log(msg)


def clean_wxid(value: str) -> str:
    value = str(value or "").strip()
    m = _SUFFIXED_WXID_RE.fullmatch(value)
    return m.group(1) if m else value


def detect_image_type(data: bytes) -> str:
    for magic, ext in MAGICS:
        if data.startswith(magic):
            if ext == "webp" and data[8:12] not in (b"WEBP", b"WAVE"):
                return ""
            return ext
    return ""


# ---------------------------------------------------------------
# wxgf：微信 4.1 新图片格式，容器里是一段静态 HEVC 码流，转成 JPEG 才能在浏览器里显示
# ---------------------------------------------------------------
_WXGF_PARTITION_START = b"\x00\x00\x00\x01\x40\x01"  # 起始码 + VPS
_WXGF_MAX_PIXELS = 50_000_000
_WXGF_TIMEOUT = 30.0
_wxgf_failures: set[bytes] = set()


def _find_ffmpeg() -> str:
    import shutil

    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return ""


def _wxgf_hevc_partitions(data: bytes) -> list[bytes]:
    """按「起始码 + VPS」切出各 HEVC 分区（带透明度时为 [alpha, 画面]）。"""
    starts: list[int] = []
    pos = data.find(_WXGF_PARTITION_START, 4)
    while pos >= 0 and len(starts) < 2:
        starts.append(pos)
        pos = data.find(_WXGF_PARTITION_START, pos + len(_WXGF_PARTITION_START))
    if not starts:
        return []
    partitions = []
    for start, limit in zip(starts, starts[1:] + [len(data)]):
        size = int.from_bytes(data[start - 4:start], "big")
        if not 0 < size <= limit - start:
            return []
        partitions.append(data[start:start + size])
    return partitions


def _hevc_picture_count(stream: bytes) -> int:
    """码流里的编码图像数：VCL NAL 且 first_slice_segment_in_pic_flag=1。"""
    count, units, pos = 0, 0, stream.find(b"\x00\x00\x01")
    while 0 <= pos < len(stream) - 5:
        units += 1
        if units > 4096:
            return max(count, 2)
        if (stream[pos + 3] >> 1) & 0x3F < 32 and stream[pos + 5] & 0x80:
            count += 1
        pos = stream.find(b"\x00\x00\x01", pos + 3)
    return count


def wxgf_to_jpeg(data: bytes) -> bytes | None:
    """把单帧、不透明的 wxgf 转成 JPEG；动图 / 带透明度 / 解码失败返回 None。"""
    import subprocess

    if not data.startswith(b"wxgf"):
        return None
    if data[:64] in _wxgf_failures:
        return None
    exe = _find_ffmpeg()
    if not exe:
        return None
    partitions = _wxgf_hevc_partitions(data)
    if not partitions or _hevc_picture_count(partitions[-1]) != 1:
        return None

    def run(stream: bytes, out_args: list[str]) -> bytes:
        r = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-xerror", "-err_detect", "explode",
                            "-max_pixels", str(_WXGF_MAX_PIXELS), "-f", "hevc", "-i", "pipe:0", "-frames:v", "1",
                            *out_args, "pipe:1"], input=stream, capture_output=True, timeout=_WXGF_TIMEOUT,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout if r.returncode == 0 else b""

    try:
        for alpha in partitions[:-1]:
            plane = run(alpha, ["-f", "rawvideo", "-pix_fmt", "gray"])
            if not plane or plane.count(b"\xff") != len(plane):
                _wxgf_failures.add(data[:64])
                return None
        out = run(partitions[-1], ["-f", "image2pipe", "-codec:v", "mjpeg", "-q:v", "3"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if not out.startswith(b"\xff\xd8\xff"):
        _wxgf_failures.add(data[:64])
        return None
    return out


def _aes_ecb(key16: bytes, data: bytes) -> bytes:
    return AES.new(key16[:16], AES.MODE_ECB).decrypt(data)


def decrypt_v4(data: bytes, xor_key: int, aes_key: bytes) -> bytes:
    """V4-V1 / V4-V2 文件：AES-ECB 头部 + 明文中段 + XOR 尾部。"""
    signature, aes_size, xor_size = _unpack_header(data)
    if signature is None:
        raise ValueError("不是 V4 图片")
    aes_size += AES.block_size - aes_size % AES.block_size
    rest = data[HEADER_LEN:]
    aes_data = rest[:aes_size]
    head = _aes_ecb(aes_key, aes_data)
    pad = head[-1] if head else 0
    if 0 < pad <= AES.block_size and head.endswith(bytes([pad]) * pad):
        head = head[:-pad]
    else:
        raise ValueError("AES 解密结果填充非法（图片密钥可能不正确）")
    mid = rest[aes_size:len(rest) - xor_size] if xor_size > 0 else rest[aes_size:]
    tail = _xor_bytes(rest[len(rest) - xor_size:], xor_key) if xor_size > 0 else b""
    return head + mid + tail


_XOR_TABLES: dict[int, bytes] = {}


def _xor_bytes(data: bytes, key: int) -> bytes:
    """单字节异或，用 translate 表实现（比逐字节循环快上百倍）。"""
    key &= 0xFF
    table = _XOR_TABLES.get(key)
    if table is None:
        table = bytes(b ^ key for b in range(256))
        _XOR_TABLES[key] = table
    return data.translate(table)


def _unpack_header(data: bytes):
    if len(data) < HEADER_LEN:
        return None, 0, 0
    import struct

    signature, aes_size, xor_size = struct.unpack("<6sLLx", data[:HEADER_LEN])
    return signature, aes_size, xor_size


def decrypt_v3(data: bytes, xor_key: int) -> bytes:
    return _xor_bytes(data, xor_key)


def guess_xor_key(data: bytes) -> int | None:
    """无文件头的 .dat：用已知图片/视频魔数反推单字节 XOR 键。"""
    checks = [(0, b"\xff\xd8\xff"), (0, b"\x89PNG\r\n\x1a\n"), (0, b"GIF8"), (0, b"RIFF"),
              (4, b"ftyp"), (0, b"wxgf")]
    for off, magic in checks:
        if len(data) < off + len(magic):
            continue
        key = data[off] ^ magic[0]
        if all((data[off + i] ^ key) == magic[i] for i in range(len(magic))):
            return key
    return None


def decode_dat(data: bytes, xor_key: int | None = None, aes_key: bytes | None = None):
    """解密 .dat，返回 (明文字节, 扩展名)；无法识别返回 (None, 原因)。"""
    img = detect_image_type(data[:16])
    if img:
        return data, img
    if data[:6] == V2_MAGIC:
        if not aes_key:
            return None, "缺少图片密钥（V2）"
        try:
            out = decrypt_v4(data, int(xor_key or 0), aes_key)
        except Exception as e:
            return None, f"解密失败：{e}"
        ext = detect_image_type(out[:16])
        return (out, ext) if ext else (None, "解密后不是可识别的图片")
    if data[:6] == V1_MAGIC:
        try:
            out = decrypt_v4(data, int(xor_key or 0), V1_FIXED_KEY)
        except Exception as e:
            return None, f"解密失败：{e}"
        ext = detect_image_type(out[:16])
        return (out, ext) if ext else (None, "解密后不是可识别的图片")
    key = xor_key if xor_key is not None else guess_xor_key(data)
    if key is None:
        key = guess_xor_key(data)
    if key is None:
        return None, "未知的加密格式"
    out = decrypt_v3(data, key)
    ext = detect_image_type(out[:16])
    if ext:
        return out, ext
    if out[:8] == b"\x00\x00\x00\x18ftyp" or out[4:8] == b"ftyp":
        return out, "mp4"
    return None, "解密后不是可识别的媒体"


# ---------------------------------------------------------------
# 模板：用一张真实 V2 缩略图做密钥校验
# ---------------------------------------------------------------
class Template:
    def __init__(self, path: str):
        self.path = path
        with open(path, "rb") as f:
            head = f.read(HEADER_LEN + 16)
            f.seek(-2, os.SEEK_END)
            tail = f.read(2)
        self.ciphertext = head[HEADER_LEN: HEADER_LEN + 16]
        self.tail_xor = (tail[0] ^ 0xFF) if len(tail) == 2 and (tail[0] ^ 0xFF) == (tail[1] ^ 0xD9) else None


def find_templates(account_dir: str, limit: int = 64) -> list[Template]:
    """找最近的 V2 缩略图（*_t.dat）作为校验模板。"""
    attach = os.path.join(account_dir, "msg", "attach")
    newest: list[tuple[int, str]] = []
    try:
        chats = sorted(
            (os.path.join(attach, n) for n in os.listdir(attach)),
            key=lambda p: _mtime(p), reverse=True)
    except OSError:
        return []
    for chat in chats[:300]:
        try:
            months = sorted(os.listdir(chat), reverse=True)
        except OSError:
            continue
        for month in months:
            img_dir = os.path.join(chat, month, "Img")
            try:
                names = os.listdir(img_dir)
            except OSError:
                continue
            for n in names:
                if n.lower().endswith("_t.dat"):
                    p = os.path.join(img_dir, n)
                    newest.append((_mtime(p), p))
                    if len(newest) >= limit * 4:
                        break
            if len(newest) >= limit * 4:
                break
        if len(newest) >= limit * 4:
            break
    newest.sort(reverse=True)
    out: list[Template] = []
    for _mt, p in newest:
        try:
            with open(p, "rb") as f:
                if f.read(6) != V2_MAGIC:
                    continue
            out.append(Template(p))
        except OSError:
            continue
        if len(out) >= limit:
            break
    return out


def _mtime(path: str) -> int:
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return 0


def infer_xor_key(templates: list[Template]) -> int | None:
    keys = [t.tail_xor for t in templates if t.tail_xor is not None]
    return Counter(keys).most_common(1)[0][0] if keys else None


def aes_key_ok(aes_key: str, templates: list[Template]) -> bool:
    try:
        first = _aes_ecb(aes_key.encode("ascii"), templates[0].ciphertext)
    except (ValueError, UnicodeEncodeError):
        return False
    return bool(detect_image_type(first))


def xor_for_key(aes_key: str, templates: list[Template]) -> int | None:
    """AES 键验证通过后，用解出为 JPEG 的模板尾部推断 XOR 键。"""
    keys = []
    for t in templates:
        try:
            plain = _aes_ecb(aes_key.encode("ascii"), t.ciphertext)
        except (ValueError, UnicodeEncodeError):
            return None
        if plain.startswith(b"\xff\xd8\xff") and t.tail_xor is not None:
            keys.append(t.tail_xor)
    return Counter(keys).most_common(1)[0][0] if keys else None


# ---------------------------------------------------------------
# 1) 本地推导
# ---------------------------------------------------------------
def kvcomm_dirs() -> list[str]:
    appdata = os.environ.get("APPDATA", "")
    return [os.path.join(appdata, "Tencent", "xwechat", "net", "kvcomm")]


def kvcomm_codes(kvcomm_dir: str) -> list[int]:
    codes: set[int] = set()
    try:
        for name in os.listdir(kvcomm_dir):
            m = _KVCOMM_FILE_RE.match(name)
            if m:
                code = int(m.group(1))
                if 0 < code <= 0xFFFFFFFF:
                    codes.add(code)
    except OSError:
        pass
    return sorted(codes)


def derive_local(account_dir: str, templates: list[Template]) -> tuple[int, str] | None:
    """返回 (xor_key, aes_key)，本地推导失败返回 None。"""
    if not templates:
        return None
    base = os.path.basename(os.path.normpath(account_dir))
    wxids = []
    for w in (clean_wxid(base), base):
        if w and w not in wxids:
            wxids.append(w)
    inferred = infer_xor_key(templates)
    for kd in kvcomm_dirs():
        codes = kvcomm_codes(kd)
        if inferred is not None:
            codes.sort(key=lambda c: (c & 0xFF != inferred, c))
        for wxid in wxids:
            for code in codes:
                aes = hashlib.md5(f"{code}{wxid}".encode()).hexdigest()[:16]
                if aes_key_ok(aes, templates):
                    return code & 0xFF, aes
    return None


# ---------------------------------------------------------------
# 2) 内存扫描
# ---------------------------------------------------------------
class _Mem:
    def __init__(self, pid: int):
        import ctypes.wintypes as wt

        self.k32 = ctypes.windll.kernel32
        self.k32.OpenProcess.restype = wt.HANDLE
        self.k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        self.k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t,
                                               ctypes.POINTER(ctypes.c_size_t)]
        self.k32.VirtualQueryEx.restype = ctypes.c_size_t
        self.k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t]
        self.k32.CloseHandle.argtypes = [wt.HANDLE]
        self.handle = self.k32.OpenProcess(0x0410, False, pid)

    def read(self, addr: int, size: int):
        if not self.handle or size <= 0:
            return b""
        buf = ctypes.create_string_buffer(size)
        n = ctypes.c_size_t(0)
        if self.k32.ReadProcessMemory(self.handle, ctypes.c_uint64(addr), buf, size, ctypes.byref(n)) and n.value:
            return buf.raw[: min(n.value, size)]
        return b""

    def regions(self):
        import ctypes.wintypes as wt

        class MBI(ctypes.Structure):
            _fields_ = [("BaseAddress", ctypes.c_uint64), ("AllocationBase", ctypes.c_uint64),
                        ("AllocationProtect", wt.DWORD), ("PartitionId", wt.WORD), ("_pad", wt.WORD),
                        ("RegionSize", ctypes.c_uint64), ("State", wt.DWORD),
                        ("Protect", wt.DWORD), ("Type", wt.DWORD)]

        writable = {0x04, 0x08, 0x40, 0x80}
        regs, addr, mbi = [], 0, MBI()
        while addr < 0x7FFFFFFFFFFF:
            if self.k32.VirtualQueryEx(self.handle, ctypes.c_uint64(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
                break
            if mbi.State == 0x1000 and not (mbi.Protect & 0x101) and (mbi.Protect & 0xFF) in writable \
                    and 0 < mbi.RegionSize <= 50 * 1024 * 1024:
                regs.append((mbi.BaseAddress, mbi.RegionSize))
            nxt = mbi.BaseAddress + mbi.RegionSize
            if nxt <= addr:
                break
            addr = nxt
        return regs


def _candidates(data: bytes):
    for m in _ASCII_RUN_RE.finditer(data):
        if m.end() - m.start() == 32:
            yield m.group()[:16].decode("ascii")
    for m in _UTF16_RUN_RE.finditer(data):
        if m.end() - m.start() == 64:
            yield m.group()[::2][:16].decode("ascii")


def scan_memory(templates: list[Template], timeout: float = 90.0) -> tuple[int, str] | None:
    """在微信进程内存中找 AES 键，返回 (xor_key, aes_key) 或 None。"""
    from .wcdb import find_wechat_pids

    if sys.platform != "win32":
        return None
    pids = find_wechat_pids()
    if not pids:
        log("[图片密钥] 未检测到 Weixin.exe 进程")
        return None
    deadline = time.monotonic() + timeout
    seen: set[str] = set()
    for pid, _m in pids:
        mem = _Mem(pid)
        if not mem.handle:
            log(f"[图片密钥] 无法打开进程 PID={pid}，请以管理员身份运行")
            continue
        try:
            regs = mem.regions()
            log(f"[图片密钥] PID {pid}: 扫描 {len(regs)} 个内存区域")
            for base, size in regs:
                if time.monotonic() > deadline:
                    return None
                off, tail = 0, b""
                while off < size:
                    chunk = mem.read(base + off, min(4 * 1024 * 1024, size - off))
                    if not chunk:
                        tail = b""
                        off += 4 * 1024 * 1024
                        continue
                    data = tail + chunk
                    for key in _candidates(data):
                        if key in seen:
                            continue
                        seen.add(key)
                        if aes_key_ok(key, templates):
                            x = xor_for_key(key, templates)
                            if x is not None:
                                return x, key
                    tail = data[-68:]
                    off += len(chunk)
        finally:
            mem.k32.CloseHandle(mem.handle)
    return None


def verify_pair(xor_key: int, aes_key: str, templates: list[Template]) -> bool:
    try:
        return xor_for_key(aes_key, templates) == xor_key and bool(aes_key_ok(aes_key, templates))
    except (ValueError, UnicodeEncodeError):
        return False


def resolve(account_dir: str) -> tuple[int, str] | None:
    """完整流程：本地推导 → 内存扫描。返回 (xor_key, aes_key) 或 None。"""
    templates = find_templates(account_dir)
    if not templates:
        log("[图片密钥] 未找到 V2 图片样本（该账号目录下可能没有加密图片）")
        return None
    log(f"[图片密钥] 找到 {len(templates)} 个图片样本用于校验")
    found = derive_local(account_dir, templates)
    if found:
        log(f"[图片密钥] 本地推导成功：xor=0x{found[0]:02X}（来自 kvcomm 配置）")
        return found
    log("[图片密钥] 本地推导失败，改为扫描微信进程内存…")
    found = scan_memory(templates)
    if found:
        log(f"[图片密钥] 内存扫描成功：xor=0x{found[0]:02X}")
    else:
        log("[图片密钥] 未能获得图片密钥：可在“数据与解密”页手动输入")
    return found
