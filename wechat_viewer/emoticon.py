"""表情 / 动图联网获取。

微信把收到过的表情存成本地加密缓存（cache/<月份>/Emoticon/），这种缓存无法离线解开。
但表情库 emoticon.db 和消息正文里都留着微信表情服务器上的下载地址，所以这里按下面的顺序
重新下载一份明文表情，存到软件自己的缓存目录：

    1. 本软件的缓存目录（之前下载过的直接复用）
    2. 消息正文里的地址（cdnurl 是明文，encrypturl 用消息里的 aeskey 解密）
    3. 表情库 kNonStoreEmoticonTable 里的地址（cdn_url 是明文，encrypt_url 用表里的 aes_key 解密）
    4. 缩略图（静态图，前面的地址都失效时才用）

除微信自己的表情服务器外不访问任何其他网站。
"""
from __future__ import annotations

import html
import ipaddress
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request

from . import config, imagekey
from .store import xml_attr

MAX_BYTES = 15 * 1024 * 1024      # 单个表情最大 15MB
TIMEOUT = 8                       # 每个地址的超时秒数
MISS_TTL = 24 * 3600              # 下载失败后，隔多久再试
HEX32 = re.compile(r"[0-9a-f]{32}")
_HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://weixin.qq.com/"}


def safe_url(url: str) -> bool:
    """只允许访问公网的 http/https 地址，避免被数据库里的内容诱导去访问本机或内网。"""
    try:
        p = urllib.parse.urlsplit(str(url or "").strip())
        host = (p.hostname or "").strip()
        if p.scheme not in ("http", "https") or not host:
            return False
        try:
            ip = ipaddress.ip_address(host)
            return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved)
        except ValueError:
            return host != "localhost"
    except ValueError:
        return False


def image_ext(data: bytes) -> str:
    """按文件头判断是不是图片，返回扩展名；不是图片返回空串。"""
    ext = imagekey.detect_image_type(data[:16])
    if ext == "wxgf":
        return ""
    return ext if ext in ("jpg", "png", "gif", "webp") else ""


def _aes_cbc(data: bytes, key_hex: str) -> bytes | None:
    """微信表情的加密方式：AES-128-CBC，密钥和初始向量都是 aes_key（16 字节）。"""
    key_hex = (key_hex or "").strip().lower()
    if len(data) % 16 or not HEX32.fullmatch(key_hex):
        return None
    from Crypto.Cipher import AES

    try:
        plain = AES.new(bytes.fromhex(key_hex), AES.MODE_CBC, iv=bytes.fromhex(key_hex)).decrypt(data)
    except (ValueError, TypeError):
        return None
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16 and plain.endswith(bytes([pad]) * pad):
        plain = plain[:-pad]
    return plain if image_ext(plain) else None


def _download(url: str) -> bytes | None:
    if not safe_url(url):
        return None
    try:
        req = urllib.request.Request(url, headers=_HEADERS)
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 —— 地址已按 safe_url 限制为公网
            length = int(resp.headers.get("Content-Length") or 0)
            if length > MAX_BYTES:
                return None
            return resp.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        return None


class Emoticons:
    """按 md5 下载并缓存表情。同一下载只进行一次，结果落盘后反复使用。"""

    def __init__(self, store):
        self.store = store
        self.dir = config.cache_dir("emoji", store.name)
        self._rows: dict[str, dict] | None = None
        self._lock = threading.Lock()
        self._pending: set[str] = set()

    # ---- 表情库 ----
    def _catalog(self) -> dict[str, dict]:
        if self._rows is None:
            rows: dict[str, dict] = {}
            path = os.path.join(self.store.base, "emoticon", "emoticon.db")
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
                try:
                    for md5, extern, key, cdn, enc, thumb in conn.execute(
                            "SELECT md5, extern_md5, aes_key, cdn_url, encrypt_url, thumb_url "
                            "FROM kNonStoreEmoticonTable"):
                        item = {"aes_key": key or "", "cdn_url": cdn or "", "encrypt_url": enc or "", "thumb_url": thumb or ""}
                        if md5:
                            rows[md5.lower()] = item
                        if extern:
                            rows.setdefault(extern.lower(), item)
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
            self._rows = rows
        return self._rows

    # ---- 候选地址：[(地址, aes_key 或空)] ----
    def sources(self, md5: str, raw: str = "") -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []

        def add(url: str, key: str = "") -> None:
            url = html.unescape((url or "").strip())
            key = (key or "").strip().lower()
            if url and safe_url(url) and (url, key) not in out:
                out.append((url, key))

        keys = [k for k in (xml_attr(raw, "aeskey"), xml_attr(raw, "encryptaeskey")) if HEX32.fullmatch(k)]
        add(xml_attr(raw, "cdnurl"))
        row = self._catalog().get(md5.lower(), {})
        add(row.get("cdn_url", ""))
        add(xml_attr(raw, "encrypturl"), keys[0] if keys else "")
        add(row.get("encrypt_url", ""), row.get("aes_key", ""))
        add(xml_attr(raw, "cdnthumburl"))
        add(row.get("thumb_url", ""))
        add(xml_attr(raw, "thumburl"))
        return out

    # ---- 缓存 ----
    def cached(self, md5: str) -> tuple[bytes, str] | None:
        """之前下载成功的直接读缓存；返回 (数据, 扩展名)。"""
        md5 = md5.lower()
        try:
            for name in os.listdir(self.dir):
                stem, _, ext = name.partition(".")
                if stem == md5 and ext in ("gif", "png", "jpg", "webp"):
                    with open(os.path.join(self.dir, name), "rb") as f:
                        return f.read(), ext
        except OSError:
            pass
        return None

    def _miss_path(self, md5: str) -> str:
        return os.path.join(self.dir, f"{md5.lower()}.miss")

    def recently_failed(self, md5: str) -> bool:
        try:
            return time.time() - os.path.getmtime(self._miss_path(md5)) < MISS_TTL
        except OSError:
            return False

    def _save(self, md5: str, data: bytes, ext: str) -> None:
        tmp = os.path.join(self.dir, f"{md5}.{os.getpid()}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(self.dir, f"{md5}.{ext}"))
        except OSError:
            pass

    # ---- 下载 ----
    def fetch(self, md5: str, raw: str = "") -> tuple[bytes, str] | None:
        """同步下载（导出时用）。已有缓存或最近失败过时不再联网。"""
        md5 = md5.lower()
        hit = self.cached(md5)
        if hit:
            return hit
        if self.recently_failed(md5):
            return None
        with self._lock:
            self._pending.add(md5)
        try:
            for url, key in self.sources(md5, raw):
                data = _download(url)
                if not data:
                    continue
                ext = image_ext(data)
                if not ext and key:
                    plain = _aes_cbc(data, key)
                    if plain:
                        data, ext = plain, image_ext(plain)
                if ext:
                    self._save(md5, data, ext)
                    return data, ext
            try:
                with open(self._miss_path(md5), "w") as f:
                    f.write(str(int(time.time())))
            except OSError:
                pass
            return None
        finally:
            with self._lock:
                self._pending.discard(md5)

    def fetch_async(self, md5: str, raw: str = "") -> None:
        """后台下载（浏览时用）：立即返回，不拖慢页面。"""
        md5 = md5.lower()
        if self.cached(md5) or self.recently_failed(md5):
            return
        with self._lock:
            if md5 in self._pending:
                return
            self._pending.add(md5)
        threading.Thread(target=self.fetch, args=(md5, raw), daemon=True, name="emoticon").start()
