"""媒体文件定位与解码：图片(.dat)、视频、文件、语音(SILK→WAV)。"""
from __future__ import annotations

import hashlib
import io
import os
import re
import time
import wave

from . import config, imagekey

MD5_RE = re.compile(r"[0-9a-f]{32}")
_VARIANT_RE = re.compile(r"(?:_h|_t|_thumb|_b|_hd)$", re.IGNORECASE)
SCAN_DIRS = (("attach", "msg/attach"), ("video", "msg/video"), ("file", "msg/file"), ("cache", "cache"))
INDEX_VERSION = 2  # 索引结构变化时递增，旧缓存自动失效


def _walk_files(root: str):
    if not os.path.isdir(root):
        return
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in (".tmp",)]
        for fn in fns:
            yield os.path.join(dp, fn)


class MediaIndex:
    """把账号目录下的媒体文件名建成索引，一次扫描后缓存到磁盘。"""

    def __init__(self, account: str, media_dir: str):
        self.account = account
        self.media_dir = media_dir
        self.images: dict[str, list[tuple[str, str]]] = {}  # base -> [(rel, variant)]
        self.videos: dict[str, list[str]] = {}
        self.names: dict[str, list[str]] = {}               # 文件名 -> [rel]
        self.by_name_sub: dict[str, list[str]] = {}         # 仅 emoji 用：文件名包含的 md5
        self.loaded = False

    # ---- 建立 / 缓存 ----
    def _signature(self) -> list:
        sig = []
        attach = os.path.join(self.media_dir, "msg", "attach")
        if os.path.isdir(attach):
            for chat in os.listdir(attach):
                cp = os.path.join(attach, chat)
                try:
                    for month in os.listdir(cp):
                        sig.append((chat, month, int(os.path.getmtime(os.path.join(cp, month)))))
                except OSError:
                    pass
        for sub in ("msg/video", "msg/file", "cache"):
            p = os.path.join(self.media_dir, sub)
            if os.path.isdir(p):
                for d in os.listdir(p):
                    try:
                        sig.append((sub, d, int(os.path.getmtime(os.path.join(p, d)))))
                    except OSError:
                        pass
        return sorted(sig)

    def ensure(self) -> None:
        if self.loaded:
            return
        cache = os.path.join(config.DATA_DIR, "index", f"{self.account}.json")
        sig = self._signature()
        if os.path.exists(cache):
            try:
                import json

                with open(cache, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if saved.get("sig") == sig and saved.get("v") == INDEX_VERSION:
                    self.images = {k: [tuple(x) for x in v] for k, v in saved["images"].items()}
                    self.videos = saved["videos"]
                    self.names = saved["names"]
                    self.loaded = True
                    return
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.rebuild()
        self.loaded = True
        try:
            import json

            os.makedirs(os.path.dirname(cache), exist_ok=True)
            tmp = cache + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": INDEX_VERSION, "sig": sig, "images": {k: v for k, v in self.images.items()},
                           "videos": self.videos, "names": self.names}, f, ensure_ascii=False)
            os.replace(tmp, cache)
        except OSError:
            pass

    def rebuild(self) -> None:
        self.images, self.videos, self.names = {}, {}, {}
        for kind, rel in SCAN_DIRS:
            root = os.path.join(self.media_dir, *rel.split("/"))
            for path in _walk_files(root):
                name = os.path.basename(path)
                r = os.path.relpath(path, self.media_dir).replace("\\", "/")
                if kind == "attach":
                    # 只索引图片：Img 目录下的文件，或 .dat 加密图片
                    if os.path.splitext(name)[1].lower() != ".dat" and os.path.basename(os.path.dirname(path)).lower() != "img":
                        continue
                    stem = os.path.splitext(name)[0]
                    base = _VARIANT_RE.sub("", stem)
                    variant = stem[len(base):].lower().strip("_") or "o"
                    self.images.setdefault(base, []).append((r, variant))
                elif kind == "video":
                    stem = _VARIANT_RE.sub("", os.path.splitext(name)[0])
                    self.videos.setdefault(stem, []).append(r)
                elif kind == "file":
                    self.names.setdefault(name, []).append(r)
                elif kind == "cache":
                    stem = os.path.splitext(name)[0]
                    if MD5_RE.fullmatch(stem):
                        self.images.setdefault(stem, []).append((r, "o"))

    # ---- 查询 ----
    def image(self, md5s: list[str]) -> dict | None:
        """返回 {"hd": rel|None, "thumb": rel|None}。"""
        self.ensure()
        for md5 in md5s:
            md5 = md5.lower()
            hits = self.images.get(md5)
            if hits:
                out = {"hd": None, "thumb": None}
                for rel, variant in hits:
                    if variant in ("h", "hd") and not out["hd"]:
                        out["hd"] = rel
                    elif variant in ("t",) and not out["thumb"]:
                        out["thumb"] = rel
                    elif variant == "o":
                        out["hd"] = out["hd"] or rel
                        out["thumb"] = out["thumb"] or rel
                return out if (out["hd"] or out["thumb"]) else None
        return None

    def video(self, keys: list[str]) -> dict | None:
        """返回 {"mp4": rel|None, "thumb": rel|None}。"""
        self.ensure()
        for k in keys:
            hits = self.videos.get(k.lower())
            if not hits:
                continue
            out = {"mp4": next((r for r in hits if r.lower().endswith(".mp4")), None),
                   "thumb": next((r for r in hits if "thumb" in r.lower()), None)}
            if out["mp4"]:
                return out
        return None

    def file(self, filename: str, size: int | None = None) -> str | None:
        self.ensure()
        hits = self.names.get(filename)
        if not hits:
            # 文件名可能被微信截断/改写，做包含匹配
            stem, ext = os.path.splitext(filename)
            cands = [n for n in self.names if n.startswith(stem[:24]) and n.endswith(ext)]
            hits = self.names.get(cands[0]) if cands else None
        if not hits:
            return None
        if size:
            for rel in hits:
                try:
                    if os.path.getsize(os.path.join(self.media_dir, rel)) == size:
                        return rel
                except OSError:
                    continue
        return sorted(hits)[-1]

    def emoji(self, md5: str) -> str | None:
        """表情包文件通常直接以 md5 命名（在 cache 或 attach 下）。"""
        self.ensure()
        hit = self.images.get(md5.lower())
        return hit[0][0] if hit else None


def image_dims(data: bytes) -> tuple[int, int] | None:
    """从文件头读出图片的宽高（PNG / GIF / JPEG / WebP），读不出返回 None。"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            import struct

            w, h = struct.unpack(">II", data[16:24])
            return w, h
        if data[:6] in (b"GIF87a", b"GIF89a"):
            import struct

            w, h = struct.unpack("<HH", data[6:10])
            return w, h
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            if data[12:16] == b"VP8 ":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return w, h
            if data[12:16] == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if data[:2] == b"\xff\xd8":
            pos = 2
            while pos + 9 < len(data) and pos < 1_000_000:
                if data[pos] != 0xFF:
                    pos += 1
                    continue
                marker = data[pos + 1]
                if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                    pos += 2
                    continue
                if pos + 4 > len(data):
                    break
                seg_len = int.from_bytes(data[pos + 2:pos + 4], "big") - 2
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    import struct

                    h, w = struct.unpack(">HH", data[pos + 5:pos + 9])
                    return w, h
                if seg_len <= 0:
                    break
                pos += 2 + seg_len
    except (IndexError, ValueError):
        pass
    return None


class MediaResolver:
    """解码 + 磁盘缓存。解码结果缓存在 data/cache/<account>/ 下。"""

    def __init__(self, account: str, media_dir: str):
        self.account = account
        self.media_dir = media_dir
        self.index = MediaIndex(account, media_dir)
        self.xor_key: int | None = None
        self.aes_key: str = ""
        self.cache = config.cache_dir("media", account)

    def set_keys(self, xor_key, aes_key: str) -> None:
        self.xor_key = int(xor_key) if xor_key is not None else None
        self.aes_key = aes_key or ""

    def abs(self, rel: str) -> str:
        p = os.path.normpath(os.path.join(self.media_dir, *rel.split("/")))
        base = os.path.normpath(self.media_dir)
        if not (p == base or p.startswith(base + os.sep)):
            raise ValueError("非法路径")
        return p

    def resolve_path(self, rel: str) -> tuple[bytes, str]:
        """读取并解码一个媒体文件，返回 (数据, 扩展名)。"""
        path = self.abs(rel)
        try:
            st = os.stat(path)
        except OSError as e:
            raise ValueError(f"媒体文件不存在：{os.path.basename(rel)}") from e
        key = hashlib.sha1(f"{rel}|{st.st_size}|{int(st.st_mtime)}|{self.aes_key}|{self.xor_key}".encode()).hexdigest()
        cache = os.path.join(self.cache, key)
        if os.path.exists(cache):
            with open(cache, "rb") as f:
                data = f.read()
            return data, imagekey.detect_image_type(data[:16]) or "bin"
        with open(path, "rb") as f:
            data = f.read()
        ext = imagekey.detect_image_type(data[:16])
        if ext == "wxgf":
            converted = imagekey.wxgf_to_jpeg(data)
            if converted is None:
                raise ValueError("wxgf 图片无法转换（可能是动图，或缺少 ffmpeg）")
            data, ext = converted, "jpg"
        if not ext:
            if data[4:8] == b"ftyp":
                ext = "mp4"
            elif rel.lower().endswith(".dat"):
                out, why = imagekey.decode_dat(data, self.xor_key, self.aes_key.encode() if self.aes_key else None)
                if out is None:
                    raise ValueError(why)
                data, ext = out, imagekey.detect_image_type(out[:16]) or "bin"
                if ext == "wxgf":
                    converted = imagekey.wxgf_to_jpeg(out)
                    if converted is None:
                        raise ValueError("wxgf 图片无法转换（可能是动图，或缺少 ffmpeg）")
                    data, ext = converted, "jpg"
            else:
                ext = os.path.splitext(rel)[1].lstrip(".").lower() or "bin"
        if ext in ("jpg", "png", "gif", "webp", "mp4"):
            tmp = cache + f".{os.getpid()}.tmp"
            try:
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, cache)
            except OSError:
                pass
        return data, ext

    def image_bytes(self, hd: str | None, thumb: str | None) -> tuple[bytes, str]:
        """优先原图；原图缺失或是浏览器不支持的 wxgf 时退回缩略图。"""
        reasons = []
        for rel in (hd, thumb):
            if not rel:
                continue
            try:
                data, ext = self.resolve_path(rel)
            except (ValueError, OSError) as e:
                reasons.append(str(e))
                continue
            if ext in ("jpg", "png", "gif", "webp"):
                return data, ext
            reasons.append(f"{ext} 格式")
        raise ValueError("；".join(dict.fromkeys(reasons)) or "没有可用的图片文件")

    def dims(self, rel: str | None) -> tuple[int, int] | None:
        """图片的原始宽高，供页面提前占位（滚动时就不会因为图片加载而跳动）。"""
        if not rel:
            return None
        try:
            return image_dims(self.resolve_path(rel)[0][:1_000_000])
        except (ValueError, OSError):
            return None


MIME = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif",
    "webp": "image/webp", "mp4": "video/mp4", "wav": "audio/wav", "mp3": "audio/mpeg",
    "bin": "application/octet-stream", "amr": "audio/amr", "silk": "application/octet-stream",
}


def mime_of(ext: str) -> str:
    return MIME.get(ext.lower(), "application/octet-stream")


def silk_to_wav(silk_chunks: list[bytes], sample_rate: int = 24000) -> bytes:
    """微信语音(SILK_V3, 前缀 0x02) 转 WAV，供浏览器播放。"""
    import pysilk

    pcm = bytearray()
    for chunk in silk_chunks:
        pcm += pysilk.decode(bytes(chunk), False, sample_rate=sample_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(pcm))
    return buf.getvalue()
