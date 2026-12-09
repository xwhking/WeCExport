"""读取已解密的微信数据库：会话、联系人、消息，并解析成统一结构。"""
from __future__ import annotations

import hashlib
import heapq
import html
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zlib  # noqa: F401  (保留：部分旧库可能使用 zlib 压缩)
from functools import lru_cache

import zstandard

from .media import MD5_RE, MediaIndex, MediaResolver

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_dc = zstandard.ZstdDecompressor()


def _connect(path: str, binary: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    if binary:
        conn.text_factory = bytes
    return conn


def _as_bytes(value) -> bytes:
    if value is None:
        return b""
    if isinstance(value, memoryview):
        return value.tobytes()
    return bytes(value)


def decode_text(value, ct) -> str:
    """WCDB 字段：WCDB_CT_*=4 表示 zstd 压缩。"""
    data = _as_bytes(value)
    if not data:
        return ""
    if ct == 4 or data[:4] == ZSTD_MAGIC:
        try:
            data = _dc.decompress(data)
        except zstandard.ZstdError:
            pass
    return data.decode("utf-8", errors="ignore")


# ---------------------------------------------------------------
# 轻量 protobuf / XML 解析
# ---------------------------------------------------------------
def _read_varint(buf: bytes, pos: int):
    result, shift = 0, 0
    while pos < len(buf) and shift < 70:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
    raise ValueError("bad varint")


def protobuf_fields(buf: bytes) -> list[tuple[int, int, object]]:
    """返回 [(field_no, wire_type, value)]，解析失败返回已解析部分。"""
    out, pos = [], 0
    try:
        while pos < len(buf):
            tag, pos = _read_varint(buf, pos)
            fno, wt = tag >> 3, tag & 7
            if wt == 0:
                val, pos = _read_varint(buf, pos)
            elif wt == 1:
                val, pos = buf[pos:pos + 8], pos + 8
            elif wt == 2:
                n, pos = _read_varint(buf, pos)
                val, pos = buf[pos:pos + n], pos + n
            elif wt == 5:
                val, pos = buf[pos:pos + 4], pos + 4
            else:
                break
            if pos > len(buf):
                break
            out.append((fno, wt, val))
    except (ValueError, IndexError):
        pass
    return out


def protobuf_hex_strings(buf: bytes) -> list[str]:
    """递归收集 protobuf 里所有 32 位十六进制串（图片/视频的 md5、文件标识）。"""
    found: list[str] = []
    seen: set[int] = set()

    def walk(data: bytes, depth: int) -> None:
        if depth > 4 or not data:
            return
        for _fno, wt, val in protobuf_fields(data):
            if wt != 2:
                continue
            if len(val) in (32, 34, 36, 40):
                text = val.decode("ascii", errors="ignore")
                m = MD5_RE.search(text.lower())
                if m and m.group(0) not in found:
                    found.append(m.group(0))
                    continue
            if len(val) == 16 and not all(32 <= b < 127 for b in val):
                h = val.hex()
                if h not in found:
                    found.append(h)
                continue
            if len(val) > 4 and id(val) not in seen:
                seen.add(id(val))
                walk(val, depth + 1)

    walk(buf, 0)
    return found


# 标签里的属性串可能很长（表情 / 红包的 href 动辄上千字符），所以上限放得很宽：
# 之前卡在 200 字符，结果 <emoji ...> <w_c_custom_link href="..."> 这类标签整段漏到了界面上。
_TAG_RE = re.compile(r"<[^<>]{0,8000}>")
_WXID_RE = re.compile(r"\$?(wxid_[0-9A-Za-z_]+)")
_SYS_TPL_RE = re.compile(r"\$(\w+)\$")


def _untag(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s or "", flags=re.S)
    return html.unescape(_TAG_RE.sub("", s)).strip()


def summarize_content(q: str) -> str:
    """把“被引用的那条消息”的原文压成一句可读的话。

    引用块里存的是被引用消息的原始 XML（表情 / 图片 / 视频 / 语音 / 红包 / 小程序…），
    直接显示会是一大坨标签，所以这里统一翻成 [表情]、[图片] 这样的短文字。
    """
    s = html.unescape(q or "").strip()          # 引用内容常被转义成 &lt;msg&gt;…，先还原再看标签
    if not s:
        return ""
    s = re.sub(r"^[^\n:<]{1,80}:\s*(?=<)", "", s)  # 群聊消息的前缀 "wxid_xxx: "（后面紧跟 XML 时才剥掉）
    head = s[:600].lower()
    if "hongbao" in head or "redpacket" in head:
        return "[红包]"
    if "<wcpayinfo" in head or "<paysubtype" in head or "<feedesc" in head:
        return "[转账]"
    if "<emoji" in head or "<gameext" in head:
        return "[表情]"
    if "<img" in head or "<image" in head or "<picurl" in head:
        return "[图片]"
    if "<videomsg" in head:
        return "[视频]"
    if "<voicemsg" in head:
        return "[语音]"
    if "<location" in head or "<poiname" in head:
        return "[位置]"
    if "<appmsg" in head:
        return (xml_tag(s, "title") or xml_tag(s, "des") or "[应用消息]")[:120]
    if "<" in s:
        s = _untag(s)
    return re.sub(r"\s+", " ", s).strip()[:200]


def xml_attr(xml: str, name: str) -> str:
    m = re.search(r"\b" + re.escape(name) + r'\s*=\s*"([^"]*)"', xml or "")
    return html.unescape(m.group(1)) if m else ""


def xml_tag(xml: str, name: str) -> str:
    m = re.search(r"<" + re.escape(name) + r"(?:\s[^>]*)?>(.*?)</" + re.escape(name) + r">", xml or "", re.S)
    if not m:
        return ""
    return _untag(m.group(1))


def xml_block(xml: str, name: str) -> str:
    m = re.search(r"<" + re.escape(name) + r"(?:\s[^>]*)?>(.*?)</" + re.escape(name) + r">", xml or "", re.S)
    return m.group(1) if m else ""


def voice_transcript(packed: bytes) -> str:
    """微信自带的语音转文字结果：packed_info_data 顶层字段 5 → 嵌套字段 1==2，字段 2 为文本。"""
    for fno, wt, val in protobuf_fields(packed):
        if fno != 5 or wt != 2:
            continue
        status, text = None, b""
        for n, w, v in protobuf_fields(val):
            if n == 1 and w == 0:
                status = v
            elif n == 2 and w == 2:
                text = v
        if status == 2 and text:
            try:
                return text.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue
    return ""


def human_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def fmt_time(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(int(ts))) if ts else ""


def _sig_json(sig: tuple) -> list:
    """把 (库名, (修改时间, 大小)) 的签名转成能存进 JSON 的普通列表。"""
    return [[str(a), [int(b[0]), int(b[1])]] for a, b in sig]


# ---------------------------------------------------------------
# 账号自己的头像 / 昵称（数据与解密页用）
# ---------------------------------------------------------------
def resolve_base(decrypted_dir: str) -> str:
    """兼容两种目录层级：<目录>/session/session.db 与 <目录>/db_storage/session/session.db。"""
    if decrypted_dir and not os.path.exists(os.path.join(decrypted_dir, "session", "session.db")) \
            and os.path.isdir(os.path.join(decrypted_dir, "db_storage")):
        return os.path.join(decrypted_dir, "db_storage")
    return decrypted_dir or ""


def self_usernames(name: str) -> list[str]:
    """号主自己的 username 候选。

    账号目录名形如 wxid_xxx_yyyy（后面 4 位是本机生成的后缀），而数据库里存的 username 是不带后缀的
    wxid_xxx，所以两种写法都要试一遍。
    """
    out = [name or ""]
    m = re.match(r"^(wxid_[0-9A-Za-z]+)_[0-9a-f]{4}$", name or "")
    if m and m.group(1) not in out:
        out.append(m.group(1))
    return [u for u in out if u]


def self_profile(decrypted_dir: str, name: str) -> dict:
    """只读头像库和联系人库，取号主自己的头像与昵称。

    不碰消息库，所以很快；账号还没解密时返回空值，界面用占位头像。
    """
    out: dict = {"avatar": None, "nickname": "", "url": ""}
    base = resolve_base(decrypted_dir)
    if not base or not os.path.isdir(base):
        return out
    cands = self_usernames(name)
    head = os.path.join(base, "head_image", "head_image.db")
    if os.path.exists(head):
        try:
            conn = _connect(head)
            try:
                for u in cands:
                    row = conn.execute(
                        "SELECT image_buffer FROM head_image WHERE username=? ORDER BY update_time DESC LIMIT 1",
                        (u,)).fetchone()
                    if row and row[0]:
                        out["avatar"] = _as_bytes(row[0])
                        break
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass
    contact = os.path.join(base, "contact", "contact.db")
    if os.path.exists(contact):
        try:
            conn = _connect(contact)
            try:
                cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(contact)")}
                url_cols = [c for c in ("small_head_url", "big_head_url") if c in cols]
                sql = "SELECT nick_name, remark" + "".join(f", [{c}]" for c in url_cols) + " FROM contact WHERE username=?"
                for u in cands:
                    row = conn.execute(sql, (u,)).fetchone()
                    if row:
                        out["nickname"] = str(row[0] or row[1] or "").strip()
                        out["url"] = next((str(v) for v in row[2:] if v), "")
                        break
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass
    return out


def _looks_like_image(data: bytes) -> bool:
    return (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"
            or data[:6] in (b"GIF87a", b"GIF89a") or data[:4] == b"RIFF")


_AVATAR_MEM: dict[str, bytes] = {}


def fetch_avatar(url: str, cache_dir: str = "") -> bytes | None:
    """按联系人表里记录的头像地址联网下载一张头像（本地头像库没有时用）。

    下载结果会缓存到内存和 cache_dir，下次不用再联网。只下载图片，不上传任何数据。
    """
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    hit = _AVATAR_MEM.get(key)
    if hit:
        return hit
    path = os.path.join(cache_dir, key) if cache_dir else ""
    if path and os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                data = f.read()
            if _looks_like_image(data):
                _AVATAR_MEM[key] = data
                return data
        except OSError:
            pass
    try:
        import urllib.request

        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:  # noqa: S310 —— 地址来自本机数据库，且已限定 http(s)
            data = r.read(3_000_000)
    except Exception:  # noqa: BLE001 —— 网络不通、超时、地址失效都当作“没有头像”
        return None
    if not _looks_like_image(data):
        return None
    _AVATAR_MEM[key] = data
    if path:
        try:
            os.makedirs(cache_dir, exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)
        except OSError:
            pass
    return data


def avatar_cache_dir() -> str:
    from . import config

    return os.path.join(config.DATA_DIR, "cache", "avatars")


def _summary_text(summary: str, last_type: int) -> str:
    t = int(last_type or 0) & 0xFFFFFFFF
    text = re.sub(r"^[^\n]{1,80}:\n", "", summary or "", count=1).replace("\r", "").replace("\n", " ").strip()
    if not text:
        return {3: "[图片]", 34: "[语音]", 43: "[视频]", 47: "[表情]", 49: "[链接/文件]"}.get(t, "")
    if text.startswith("<"):
        return _untag(text)[:120]
    return text[:120]


# ---------------------------------------------------------------
# 会话分类
# ---------------------------------------------------------------
# 微信内置的功能号 / 系统账号：既不是好友，也不算公众号，单独归到“其他”
SYSTEM_USERNAMES = {
    "filehelper", "weixin", "weixin_notify", "qqmail", "qqsafe", "notifymessage",
    "notification_message", "notification_messages", "newsapp", "fmessage", "medianote",
    "floatbottle", "qmessage", "tmessage", "brandsessionholder", "brandservicesessionholder",
    "shake", "bottle", "email", "linkedin", "wechat_id_verify",
}

# 分类结果 -> 前端顶部的大类（单聊 / 群聊 / 公众号 / 企业微信 / 其他）
KIND_GROUP = "group"        # 群聊：username 以 @chatroom 结尾，contact.local_type=2
KIND_FRIEND = "friend"      # 单聊·好友：contact.local_type=1 或 3
KIND_STRANGER = "stranger"  # 单聊·非好友：联系人表里没有，或 local_type=0
KIND_OFFICIAL = "official"  # 公众号 / 服务号：gh_ 开头、在 biz_info 里，或 verify_flag≠0
KIND_WECOM = "wecom"        # 企业微信：@openim / @qy_u 结尾，或 ww_ 开头
KIND_SYSTEM = "system"      # 系统与功能号：文件传输助手、微信团队、服务通知等

KIND_CATEGORIES = {
    KIND_FRIEND: "chat", KIND_STRANGER: "chat", KIND_GROUP: "group",
    KIND_OFFICIAL: "official", KIND_WECOM: "wecom", KIND_SYSTEM: "other",
}


def kind_category(kind: str) -> str:
    """把细分类型归到界面上的大类。"""
    return KIND_CATEGORIES.get(kind, "other")


# ---------------------------------------------------------------
class Store:
    def __init__(self, name: str, decrypted_dir: str, media_dir: str):
        self.name = name
        self.decrypted_dir = decrypted_dir
        base = decrypted_dir
        if not os.path.exists(os.path.join(base, "session", "session.db")) \
                and os.path.isdir(os.path.join(base, "db_storage")):
            base = os.path.join(base, "db_storage")
        self.base = base
        self.session_db = os.path.join(base, "session", "session.db")
        self.contact_db = os.path.join(base, "contact", "contact.db")
        self.head_db = os.path.join(base, "head_image", "head_image.db")
        msg_dir = os.path.join(base, "message")
        # 公众号 / 服务号 / 企业微信的消息表在 biz_message_N.db 里，普通会话在 message_N.db 里，
        # 两类都要读，否则 200 多个公众号会话会一片空白。
        self.message_dbs = sorted(
            os.path.join(msg_dir, n) for n in os.listdir(msg_dir)
            if re.fullmatch(r"(?:biz_)?message_\d+\.db", n)) \
            if os.path.isdir(msg_dir) else []
        self.voice_dbs = sorted(
            os.path.join(msg_dir, n) for n in os.listdir(msg_dir) if re.fullmatch(r"media_\d+\.db", n)) \
            if os.path.isdir(msg_dir) else []
        self.media = MediaResolver(name, media_dir) if media_dir and os.path.isdir(media_dir) else None
        self._table_cache: dict[str, tuple[tuple, dict]] = {}
        self._name_cache: dict[str, tuple[tuple, dict]] = {}
        self._contacts: dict | None = None
        self._biz: set[str] | None = None
        self._strangers: set[str] | None = None
        self._avatar_urls: dict[str, str] | None = None
        self._col_cache: dict[tuple[str, str], list[str]] = {}
        self._maxid_cache: dict[str, tuple[tuple, dict]] = {}
        self._seg_cache: dict[str, tuple[tuple, list]] = {}
        self._seq_cache: dict[tuple[str, str], str] = {}
        self._days_jobs: dict[str, dict] = {}
        self._self_wxid = ""
        self._counts: dict[str, tuple[tuple, int]] = {}
        self._days: dict[str, tuple[tuple, list]] = {}
        self.ok = os.path.exists(self.session_db) and bool(self.message_dbs)

    # ---- 表定位 ----
    def _tables(self, db: str) -> dict:
        try:
            st = os.stat(db)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        hit = self._table_cache.get(db)
        if hit and hit[0] == sig:
            return hit[1]
        tables: dict[str, str] = {}
        try:
            conn = _connect(db)
            try:
                for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    tables[str(n).lower()] = db
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        self._table_cache[db] = (sig, tables)
        return tables

    def _db_sig(self, db: str) -> tuple:
        try:
            st = os.stat(db)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    def table_dbs(self, table: str) -> list[str]:
        """这张消息表出现在哪些库里（一个会话的消息可能分散在多个 message_x.db 里）。"""
        table = table.lower()
        return [db for db in self.message_dbs if table in self._tables(db)]

    def table_db(self, table: str) -> str | None:
        """兼容旧调用：返回最新那个库（消息最多的分段所在库由 segments() 给出）。"""
        dbs = self.table_dbs(table)
        return dbs[0] if dbs else None

    def table_max_ids(self, db: str) -> dict[str, int]:
        """db 里每张消息表有多少行。

        消息表的 local_id 就是行号（从 1 开始连续递增），所以 max(local_id) 就是行数；
        读它只需要走一遍 b 树最右侧的叶子，瞬时完成，而 count(*) 要把整张表扫一遍
        （实测 24 万行的表要 11 秒）。这里统一用 max(local_id) 当条数。
        """
        sig = self._db_sig(db)
        hit = self._maxid_cache.get(db)
        if hit and hit[0] == sig:
            return hit[1]
        out: dict[str, int] = {}
        try:
            conn = _connect(db)
            try:
                names = [str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for name in names:
                    low = name.lower()
                    if not low.startswith("msg_"):
                        continue
                    try:
                        mx = conn.execute(f"SELECT max(local_id) FROM [{name}]").fetchone()[0]
                    except sqlite3.Error:
                        continue
                    if mx:
                        out[low] = int(mx)
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass
        self._maxid_cache[db] = (sig, out)
        return out

    def segments(self, username: str) -> list[dict]:
        """一个会话的消息分散在哪些库里，按时间从旧到新排好。

        微信把同一个会话的消息按时间分到多个 message_x.db 里（每个库大约一年），
        每个库里的 local_id 都从 1 重新开始，所以必须把全部分段拼起来才是完整聊天记录。
        返回 [{db, idx, table, n, col, min_seq, max_seq}]：n 是这个库里的条数，
        col 是排序用的字段（sort_seq 有索引，瞬时；没有就退回 create_time）。
        """
        table = self.msg_table(username)
        dbs = self.table_dbs(table)
        if not dbs:
            return []
        sig = tuple((db, self._db_sig(db)) for db in dbs)
        hit = self._seg_cache.get(table)
        if hit and hit[0] == sig:
            return hit[1]
        segs: list[dict] = []
        for db in dbs:
            n = self.table_max_ids(db).get(table, 0)
            if not n:
                continue
            col = self._seq_col(db, table)
            lo = hi = 0
            try:
                conn = _connect(db)
                try:
                    r = conn.execute(f"SELECT min([{col}]), max([{col}]) FROM [{table}]").fetchone()
                    lo, hi = int(r[0] or 0), int(r[1] or 0)
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                pass
            segs.append({"db": db, "idx": self.message_dbs.index(db), "table": table, "n": n,
                         "col": col, "min_seq": lo, "max_seq": hi})
        segs.sort(key=lambda s: (s["min_seq"], s["idx"]))
        self._seg_cache[table] = (sig, segs)
        return segs

    def _seq_col(self, db: str, table: str) -> str:
        """这张表按哪个字段排时间顺序：有 sort_seq 就用 sort_seq（有索引，取一页只要几十毫秒），
        没有才退回 create_time（没有索引，会慢）。"""
        key = (db, table.lower())
        hit = self._seq_cache.get(key)
        if hit:
            return hit
        col = "create_time"
        try:
            conn = _connect(db)
            try:
                have = {str(r[1]).lower() for r in conn.execute(f"PRAGMA table_info([{table}])")}
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            have = set()
        if "sort_seq" in have:
            col = "sort_seq"
        self._seq_cache[key] = col
        return col

    @staticmethod
    def _raw(seg: dict, ms: int) -> int:
        """把统一的毫秒时间换成这一段排序字段的原始值（sort_seq 本身就是毫秒，create_time 是秒）。"""
        return int(ms) if seg["col"] == "sort_seq" else int(ms) // 1000

    @staticmethod
    def msg_table(username: str) -> str:
        return "msg_" + hashlib.md5(username.encode("utf-8")).hexdigest()

    def _names(self, db: str) -> dict:
        try:
            st = os.stat(db)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        hit = self._name_cache.get(db)
        if hit and hit[0] == sig:
            return hit[1]
        names: dict[int, str] = {}
        try:
            conn = _connect(db, binary=True)
            try:
                for rowid, user in conn.execute("SELECT rowid, user_name FROM Name2Id"):
                    names[int(rowid)] = user.decode("utf-8", errors="ignore") if isinstance(user, bytes) else str(user)
            finally:
                conn.close()
        except sqlite3.Error:
            pass
        self._name_cache[db] = (sig, names)
        return names

    # ---- 联系人 ----
    def contacts(self) -> dict:
        if self._contacts is not None:
            return self._contacts
        info: dict[str, dict] = {}
        # 老版本数据库可能没有 verify_flag 列：先按完整字段读，失败再退回基础字段
        for sql, with_verify in (
            ("SELECT username, remark, nick_name, alias, local_type, verify_flag FROM contact", True),
            ("SELECT username, remark, nick_name, alias, local_type FROM contact", False),
        ):
            try:
                conn = _connect(self.contact_db)
                try:
                    for row in conn.execute(sql):
                        username, remark, nick, alias, local_type = row[:5]
                        verify = row[5] if with_verify else 0
                        if not username:
                            continue
                        info[username] = {"remark": remark or "", "nick": nick or "", "alias": alias or "",
                                          "type": int(local_type or 0), "verify": int(verify or 0)}
                finally:
                    conn.close()
                break
            except (sqlite3.Error, OSError):
                info.clear()
        self._contacts = info
        return info

    def _username_set(self, table: str) -> set[str]:
        """读取 contact.db 里某张表的 username 集合（表不存在时返回空集）。"""
        out: set[str] = set()
        try:
            conn = _connect(self.contact_db)
            try:
                cols = {str(r[1]).lower() for r in conn.execute(f"PRAGMA table_info([{table}])")}
                if "username" not in cols:
                    return out
                for (u,) in conn.execute(f"SELECT username FROM [{table}]"):
                    if u:
                        out.add(str(u))
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            pass
        return out

    def biz_usernames(self) -> set[str]:
        """公众号 / 服务号的扩展信息表：能进这张表的账号都是官方账号。"""
        if self._biz is None:
            self._biz = self._username_set("biz_info")
        return self._biz

    def stranger_usernames(self) -> set[str]:
        """非好友表：出现在这里、却不在 contact 里的账号，是没加过好友的对话方。"""
        if self._strangers is None:
            self._strangers = self._username_set("stranger")
        return self._strangers

    def session_kind(self, username: str) -> str:
        """判断一个会话属于哪一类（群聊 / 好友 / 非好友 / 公众号 / 企业微信 / 系统）。

        判定顺序按“最不容易误判”的排：先看 username 的固定后缀，再看系统白名单，
        最后才用 contact 表里的字段（local_type / verify_flag）和 biz_info 表。
        """
        u = username or ""
        low = u.lower()
        if low.endswith("@chatroom"):
            return KIND_GROUP
        if low.endswith("@openim") or low.endswith("@qy_u") or low.startswith("ww_"):
            return KIND_WECOM
        if low in SYSTEM_USERNAMES or u.startswith("@"):
            return KIND_SYSTEM
        c = self.contacts().get(u)
        is_biz = low.startswith("gh_") or u in self.biz_usernames()
        if c is not None:
            # verify_flag≠0 表示“需要验证的官方账号”，配合 biz_info / gh_ 前缀一起判断公众号
            if is_biz or c["verify"] or c["type"] == 4:
                return KIND_OFFICIAL
            if c["type"] in (1, 3):
                return KIND_FRIEND
            return KIND_STRANGER
        if is_biz:
            return KIND_OFFICIAL
        return KIND_STRANGER

    def kind_counts(self) -> dict[str, int]:
        """统计每个大类有多少个会话（给界面上的分类标签显示数量用）。"""
        counts: dict[str, int] = {}
        try:
            conn = _connect(self.session_db)
            try:
                rows = conn.execute(
                    "SELECT username FROM SessionTable WHERE is_hidden=0 AND username IS NOT NULL AND username<>''"
                ).fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return counts
        for (username,) in rows:
            if not username or str(username).startswith("@"):
                continue
            cat = kind_category(self.session_kind(username))
            counts[cat] = counts.get(cat, 0) + 1
        return counts

    def display_name(self, username: str) -> str:
        c = self.contacts().get(username)
        if c:
            return c["remark"] or c["nick"] or username
        return username

    @property
    def self_wxid(self) -> str:
        """本人（号主）的 wxid。

        判断依据：私聊表 Msg_<md5(对方)> 里只有两个人发言——对方和本人。所以“出现在最多张私聊表里的
        发送者”就是本人（对方只出现在自己那张表里）。群聊表不参与统计。

        只抽样看少量私聊表的前几十条消息（每条都是按行号直读），不扫全表；
        结果按库文件的修改时间缓存到磁盘，重启软件不用重算。
        """
        if self._self_wxid:
            return self._self_wxid
        sig = tuple((os.path.basename(db), self._db_sig(db)) for db in self.message_dbs)
        cached = self._load_self_cache(sig)
        if cached:
            self._self_wxid = cached
            return cached
        privates = [s["username"] for s in self.sessions(limit=200)
                    if not s["username"].endswith("@chatroom")][:24]
        appears: dict[str, int] = {}
        for username in privates:
            segs = self.segments(username)
            if not segs:
                continue
            seg = segs[-1]                      # 最新的一段就够了
            names = self._names(seg["db"])
            try:
                conn = _connect(seg["db"])
            except sqlite3.Error:
                continue
            try:
                rows = conn.execute(f"SELECT real_sender_id FROM [{seg['table']}] LIMIT 60").fetchall()
            except sqlite3.Error:
                continue
            finally:
                conn.close()
            for uid in {int(r[0] or 0) for r in rows}:
                user = names.get(uid, "")
                if user:
                    appears[user] = appears.get(user, 0) + 1
            if len(appears) > 1:
                ranked = sorted(appears.values(), reverse=True)
                if ranked[0] >= 8 and ranked[0] >= ranked[1] * 3:
                    break
        best = max(appears, key=appears.get) if appears else ""
        # 至少要在 3 张私聊表里出现，才认为是本人
        self._self_wxid = best if best and appears[best] >= 3 else ""
        self._save_self_cache(sig, self._self_wxid)
        return self._self_wxid

    def _self_cache_path(self) -> str:
        try:
            from . import config

            safe = re.sub(r"[^0-9A-Za-z_.-]+", "_", self.name or "account")
            return os.path.join(config.DATA_DIR, "cache", f"self_{safe}.json")
        except Exception:  # noqa: BLE001 —— 缓存目录不可用时不影响功能
            return ""

    def _load_self_cache(self, sig: tuple) -> str:
        path = self._self_cache_path()
        if not path or not os.path.isfile(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return ""
        if data.get("sig") != _sig_json(sig):
            return ""
        return str(data.get("wxid") or "")

    def _save_self_cache(self, sig: tuple, wxid: str) -> None:
        path = self._self_cache_path()
        if not path or not wxid:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"sig": _sig_json(sig), "wxid": wxid}, f)
        except OSError:
            pass

    def avatar(self, username: str) -> bytes | None:
        """头像：先查本地头像库；没有就按联系人表里记录的地址联网获取。"""
        data = self._local_avatar(username)
        if data:
            return data
        url = self.contact_avatar_url(username)
        return fetch_avatar(url, avatar_cache_dir()) if url else None

    def _local_avatar(self, username: str) -> bytes | None:
        if not os.path.exists(self.head_db):
            return None
        try:
            conn = _connect(self.head_db)
            try:
                row = conn.execute("SELECT image_buffer FROM head_image WHERE username=? ORDER BY update_time DESC LIMIT 1",
                                   (username,)).fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return None
        return _as_bytes(row[0]) if row and row[0] else None

    def contact_avatar_url(self, username: str) -> str:
        """联系人表里记录的头像地址（本地头像库里没有这个账号时用它联网获取）。"""
        if self._avatar_urls is None:
            urls: dict[str, str] = {}
            try:
                conn = _connect(self.contact_db)
                try:
                    cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(contact)")}
                    picks = [c for c in ("small_head_url", "big_head_url") if c in cols]
                    if "username" in cols and picks:
                        sql = "SELECT username, " + ", ".join(f"[{c}]" for c in picks) + " FROM contact"
                        for row in conn.execute(sql):
                            if not row[0]:
                                continue
                            urls[str(row[0])] = next((str(v) for v in row[1:] if v), "")
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                pass
            self._avatar_urls = urls
        return self._avatar_urls.get(username, "")

    # ---- 会话 ----
    def sessions(self, q: str = "", limit: int = 500, offset: int = 0, kind: str = "") -> list[dict]:
        """会话列表（按最后一条消息的时间倒序）。

        q：按备注 / 昵称 / 微信号 / 别名 / 最后一条消息的摘要模糊匹配；
        kind：只返回某个大类（chat / group / official / wecom / other），留空返回全部。
        """
        out: list[dict] = []
        try:
            conn = _connect(self.session_db)
            try:
                rows = conn.execute(
                    "SELECT username, summary, last_timestamp, last_msg_type, unread_count, sort_timestamp "
                    "FROM SessionTable WHERE is_hidden=0 AND username IS NOT NULL AND username<>'' "
                    "ORDER BY COALESCE(NULLIF(sort_timestamp,0), last_timestamp) DESC").fetchall()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return out
        q = (q or "").strip().lower()
        want = (kind or "").strip().lower()
        contacts = self.contacts()
        for username, summary, ts, last_type, unread, _sort in rows:
            if not username or username.startswith("@"):
                continue
            name = self.display_name(username)
            text = _summary_text(summary or "", last_type)
            if q:
                alias = (contacts.get(username) or {}).get("alias", "")
                haystack = " ".join((name, username, alias, text)).lower()
                if q not in haystack:
                    continue
            k = self.session_kind(username)
            if want and kind_category(k) != want:
                continue
            out.append({"username": username, "name": name, "summary": text,
                        "time": int(ts or 0), "unread": int(unread or 0),
                        "is_group": username.endswith("@chatroom"),
                        "kind": k, "category": kind_category(k)})
        return out[offset: offset + limit]

    def session_count(self) -> int:
        try:
            conn = _connect(self.session_db)
            try:
                return int(conn.execute("SELECT count(*) FROM SessionTable WHERE is_hidden=0").fetchone()[0])
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return 0

    def message_count(self, username: str) -> int:
        """会话的总条数：把分散在各库里的分段加起来（每段用 max(local_id)，瞬时）。"""
        return sum(int(s["n"]) for s in self.seg_counts(username))

    def seg_counts(self, username: str) -> list[dict]:
        """只取每个分段的条数，不去读排序键的范围：会话列表要显示 1300 多个会话的条数，
        每个会话都去开库读 min/max 会把启动拖到几十秒（实测 49 秒），这里只查内存里的表清单。"""
        table = self.msg_table(username)
        out: list[dict] = []
        for db in self.table_dbs(table):
            n = self.table_max_ids(db).get(table, 0)
            if n:
                out.append({"db": db, "idx": self.message_dbs.index(db), "table": table, "n": n})
        return out

    def range_count(self, username: str, start: int = 0, end: int = 0) -> int:
        """某个时间范围内有多少条消息（导出时用来算进度）：走 sort_seq 索引的范围计数，不扫表。"""
        total = 0
        for seg in self.segments(username):
            col = seg["col"]
            where, params = "", []
            if start:
                where += f" WHERE [{col}] >= ?"
                params.append(self._raw(seg, int(start) * 1000))
            if end:
                where += " AND" if where else " WHERE"
                where += f" [{col}] <= ?"
                params.append(self._raw(seg, int(end) * 1000))
            try:
                conn = _connect(seg["db"])
                try:
                    row = conn.execute(f"SELECT count(*) FROM [{seg['table']}]{where}", params).fetchone()
                    total += int(row[0] or 0)
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                pass
        return total

    def days(self, username: str, wait: float = 2.0) -> tuple[list[dict], bool]:
        """会话里有消息的每一天：[{day, ts, count}]，ts 是这一天第一条消息的时间（跳到某天用）。

        统计要把各分段的表扫一遍，消息多的会话可能要几秒到十几秒，所以放到后台线程里算：
        等 wait 秒还没算完就先返回“还在算”，前端隔一会儿再来取，消息列表不受影响。
        返回 (天数列表, 是否还在后台计算)。
        """
        segs = self.segments(username)
        if not segs:
            return [], False
        sig = tuple((s["db"], self._db_sig(s["db"])) for s in segs)
        job = self._days_jobs.get(username)
        if not job or job["sig"] != sig:
            job = {"sig": sig, "event": threading.Event(), "result": [], "done": False}
            self._days_jobs[username] = job
            threading.Thread(target=self._compute_days, args=(segs, job), daemon=True,
                             name=f"days-{username[:24]}").start()
        if not job["done"]:
            job["event"].wait(wait)
        if job["done"]:
            return job["result"], False
        return [], True

    def _compute_days(self, segs: list[dict], job: dict) -> None:
        """按天聚合（交给 SQLite 算，只把“天”那一行带回来，不把整张表读进内存）。"""
        per_day: dict[str, dict] = {}
        for seg in segs:
            col, table = seg["col"], seg["table"]
            if col == "sort_seq":
                sql = (f"SELECT strftime('%Y-%m-%d', sort_seq / 1000, 'unixepoch', 'localtime') AS d, "
                       f"count(*), min(sort_seq) / 1000 FROM [{table}] WHERE sort_seq > 0 GROUP BY d")
            else:
                sql = (f"SELECT strftime('%Y-%m-%d', create_time, 'unixepoch', 'localtime') AS d, "
                       f"count(*), min(create_time) FROM [{table}] WHERE create_time > 0 GROUP BY d")
            try:
                conn = _connect(seg["db"])
                try:
                    rows = conn.execute(sql).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            for day, count, first_ts in rows:
                if not day:
                    continue
                ts = int(first_ts or 0)
                item = per_day.get(day)
                if item is None:
                    per_day[day] = {"day": day, "ts": ts, "count": int(count or 0)}
                else:
                    item["count"] += int(count or 0)
                    item["ts"] = min(item["ts"], ts) if item["ts"] else ts
        job["result"] = sorted(per_day.values(), key=lambda d: d["day"])
        job["done"] = True
        job["event"].set()

    # ---- 消息 ----
    _COL_NAMES = ["local_id", "server_id", "local_type", "create_time", "real_sender_id", "message_content",
                  "compress_content", "packed_info_data", "WCDB_CT_message_content", "sort_seq"]
    _COLS = ", ".join(_COL_NAMES)
    _CT_IDX = _COL_NAMES.index("create_time")
    _SEQ_IDX = _COL_NAMES.index("sort_seq")

    def _row_key(self, seg: dict, row) -> tuple[int, int]:
        """统一的排序键 (毫秒时间, 行号)：跨库合并时用它比大小。"""
        i = self._SEQ_IDX if seg["col"] == "sort_seq" else self._CT_IDX
        v = row[i]
        ms = int(v) if (seg["col"] == "sort_seq" and v is not None) else int(v or 0) * 1000
        return ms, int(row[0] or 0)

    def _rows_from(self, db: str, table: str, where: str, params: list, order: str, limit: int | None) -> list:
        """在指定的库里按行号取一批原始行（始终按 _COL_NAMES 的顺序返回）。"""
        # 不同版本的库字段不完全一样（公众号 / 企业微信的 biz 库尤其如此）：
        # 只取这张表真正有的列，缺的列补 None。
        cols = self._select_cols(db, table)
        if not cols:
            return []
        sql = f"SELECT {', '.join(f'[{c}]' for c in cols)} FROM [{table}] {where} {order}"
        if limit:
            sql += f" LIMIT {int(limit)}"
        try:
            conn = _connect(db, binary=True)
            try:
                rows = conn.execute(sql, params).fetchall()
            finally:
                conn.close()
        except sqlite3.Error:
            return []
        if len(cols) == len(self._COL_NAMES):
            return rows
        idx = {c: i for i, c in enumerate(cols)}
        return [tuple(r[idx[c]] if c in idx else None for c in self._COL_NAMES) for r in rows]

    def _select_cols(self, db: str, table: str) -> list[str]:
        key = (db, table.lower())
        hit = self._col_cache.get(key)
        if hit is not None:
            return hit
        try:
            conn = _connect(db)
            try:
                have = {str(r[1]).lower() for r in conn.execute(f"PRAGMA table_info([{table}])")}
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            have = set()
        cols = [c for c in self._COL_NAMES if c.lower() in have]
        self._col_cache[key] = cols
        return cols

    @staticmethod
    def _parse_cur(segs: list[dict], cur: str):
        """游标 "库序号:毫秒时间:行号" → (库序号, 毫秒时间, 行号)；认不出来返回 None。"""
        try:
            parts = str(cur).split(":")
            dbidx, ms, lid = int(parts[0]), int(parts[1]), int(parts[2])
        except (ValueError, AttributeError, IndexError):
            return None
        if not any(s["idx"] == dbidx for s in segs):
            return None
        return dbidx, ms, lid

    def _page(self, segs: list[dict], limit: int, ascending: bool, bound: tuple[int, int] | None = None,
              at: int = 0) -> list[tuple]:
        """从每个分段各取一小批（走 sort_seq 索引，几十毫秒），再按时间合并出 limit 条。

        ascending=True 往新取，否则往旧取；bound=(毫秒, 行号) 表示从这一条之后 / 之前开始；
        at>0 表示从该时间点（秒）开始。返回 [(排序键, 原始行, 分段)]，顺序与取数方向一致。
        """
        got: list[tuple] = []
        for seg in segs:
            col = seg["col"]
            where, params = "", []
            if at:
                raw = self._raw(seg, int(at) * 1000)
                if seg["max_seq"] < raw:
                    continue
                where, params = f"WHERE [{col}] >= ?", [raw]
            elif bound is not None:
                braw = self._raw(seg, int(bound[0]))
                if ascending:
                    if seg["max_seq"] < braw:
                        continue
                    where, params = f"WHERE [{col}] >= ?", [braw]
                else:
                    if seg["min_seq"] > braw:
                        continue
                    where, params = f"WHERE [{col}] <= ?", [braw]
            order = f"ORDER BY [{col}] {'ASC' if ascending else 'DESC'}"
            rows = self._rows_from(seg["db"], seg["table"], where, params, order, limit + 64)
            if not rows:
                continue
            items = [(self._row_key(seg, r), r, seg) for r in rows]
            if bound is not None and not at:
                bkey = (int(bound[0]), int(bound[1]))
                if ascending:
                    items = [it for it in items if it[0] > bkey]
                else:
                    items = [it for it in items if it[0] < bkey]
            got.extend(items)
        got.sort(key=lambda it: it[0], reverse=not ascending)
        return got[:limit]

    def row_by_cur(self, username: str, cur: str):
        """按游标取单条原始行：返回 (行, 分段)；游标无效或消息不存在时返回 None。"""
        segs = self.segments(username)
        if not segs or not cur:
            return None
        parsed = self._parse_cur(segs, cur)
        if not parsed or parsed[2] <= 0:
            return None
        dbidx, _ms, lid = parsed
        seg = next((s for s in segs if s["idx"] == dbidx), None)
        if not seg:
            return None
        rows = self._rows_from(seg["db"], seg["table"], "WHERE local_id = ?", [lid], "", 1)
        return (rows[0], seg) if rows else None

    def messages(self, username: str, before: str = "", limit: int = 50, at: int = 0, after: str = "") -> list[dict]:
        """取一页消息，按时间正序返回。

        before / after：游标 "库序号:毫秒时间:行号"（由上一条 / 下一条消息的 cur 字段给出）；
        at：从这个时间点（秒）开始，跳到某一天用；都不传：最新的一页。
        每次只从数据库取 limit 条，不整表加载。
        """
        segs = self.segments(username)
        if not segs:
            return []
        limit = max(1, min(int(limit or 50), 500))
        bound = None
        ascending = False
        if at:
            ascending = True
            got = self._page(segs, limit, True, None, int(at))
            if not got:                         # 这一天之后没有消息了：给最新一页
                got = self._page(segs, limit, False)
                ascending = False
        else:
            if after:
                bound = self._parse_cur(segs, after)
                if bound:
                    bound, ascending = (bound[1], bound[2]), True
            elif before:
                bound = self._parse_cur(segs, before)
                if bound:
                    bound = (bound[1], bound[2])
            got = self._page(segs, limit, ascending, bound)
        if not ascending:
            got.reverse()
        me = self.self_wxid
        out = []
        for key, row, seg in got:
            m = self.parse_message(username, row, self._names(seg["db"]), me)
            m["cur"] = f"{seg['idx']}:{key[0]}:{key[1]}"
            out.append(m)
        return out

    def _iter_seg(self, seg: dict, start: int, end: int, batch: int):
        """把一个分段按时间正序逐批吐出来（走 sort_seq 索引，每批只取 batch 行）。"""
        col = seg["col"]
        cur_raw = self._raw(seg, int(start) * 1000) if start else 0
        hi_raw = self._raw(seg, int(end) * 1000) if end else 0
        seen: set[int] = set()
        last_raw = cur_raw
        while True:
            where = f"WHERE [{col}] >= ?"
            params = [cur_raw]
            if end:
                where += f" AND [{col}] <= ?"
                params.append(hi_raw)
            rows = self._rows_from(seg["db"], seg["table"], where, params, f"ORDER BY [{col}] ASC", batch)
            if not rows:
                return
            new = 0
            for r in rows:
                key = self._row_key(seg, r)
                raw = self._raw(seg, key[0])
                if raw != last_raw:
                    seen = set()
                    last_raw = raw
                if key[1] in seen:
                    continue
                seen.add(key[1])
                new += 1
                yield key, r, seg
            if len(rows) < batch:
                return
            if new == 0:                        # 同一毫秒的行比一批还多：跳过这一组，避免死循环
                cur_raw = last_raw + 1
                seen = set()
            else:
                cur_raw = last_raw

    def messages_range(self, username: str, start: int = 0, end: int = 0, batch: int = 1000):
        """按时间范围顺序遍历（导出用），生成器：各分段逐批取，再按时间合并，不整表加载。"""
        segs = self.segments(username)
        if not segs:
            return
        me = self.self_wxid
        names = {s["idx"]: self._names(s["db"]) for s in segs}
        merged = heapq.merge(*[self._iter_seg(s, start, end, batch) for s in segs], key=lambda it: it[0])
        for key, row, seg in merged:
            m = self.parse_message(username, row, names[seg["idx"]], me)
            m["cur"] = f"{seg['idx']}:{key[0]}:{key[1]}"
            yield m

    def parse_message(self, username: str, row, names: dict, me: str) -> dict:
        local_id, server_id, local_type, create_time, sender_id, content, compress, packed, ct1 = row[:9]
        mtype = int(local_type or 0) & 0xFFFFFFFF
        subtype = int(local_type or 0) >> 32
        text = decode_text(content, ct1)
        if not text and compress is not None:
            text = decode_text(compress, None) or text
        packed = _as_bytes(packed)
        sender = names.get(int(sender_id or 0), "") or username
        msg = {
            "id": int(local_id), "server_id": str(server_id or 0), "type": mtype, "subtype": subtype,
            "time": int(create_time or 0), "sender": sender,
            "sender_name": self.display_name(sender) if not username.endswith("@chatroom") else sender,
            "is_send": bool(me) and sender == me, "kind": "unknown", "text": "", "raw": text,
        }
        chat = username
        try:
            self._fill(msg, text, packed, chat, names)
        except Exception as e:  # noqa: BLE001 —— 单条消息解析失败不影响其余
            msg["kind"], msg["text"] = "unknown", f"[解析失败] {e}"
        if msg["kind"] == "unknown":
            msg["text"] = msg["text"] or f"[未支持的消息类型 {mtype}/{subtype}]"
        return msg

    def _group_prefix(self, text: str) -> tuple[str, str]:
        """群聊消息形如 "wxid_xxx:\\n正文"。"""
        m = re.match(r"^([^\n:<]{1,80}):\n", text or "")
        return (m.group(1), text[m.end():]) if m else ("", text)

    def _system_text(self, body: str) -> str:
        """系统提示（10000 / 10002）的正文清洗。

        原文里常见四类脏东西：图标标签 <img src="SystemMessages_xxx.png"/>、
        带超长 href 的链接标签（红包 / 转账的 <_wc_custom_link_ …>）、
        群聊里直接写出来的 $wxid_xxx，以及“邀请入群”这类要靠模板拼出来的提示。
        这里全部换成干净的一句话，微信号换成昵称。
        """
        s = body or ""
        tpl = self._sysmsg_template(s)
        if tpl:
            return self._finish_system(tpl)
        s = re.sub(r"<img\b[^>]*>", "", s)
        s = _untag(s)                                   # 标签去掉，链接里的文字（“红包”）保留
        return self._finish_system(s)

    def _sysmsg_template(self, body: str) -> str:
        """模板型系统消息：<template>"$username$"邀请"$names$"加入了群聊</template> + <link_list> 里的人名。"""
        block = xml_block(body, "sysmsgtemplate") or body
        tpl = xml_block(block, "template")
        if not tpl:
            return ""
        tpl = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", tpl, flags=re.S).strip()
        links: dict[str, str] = {}
        for name, inner in re.findall(r'<link\s+name="([^"]+)"[^>]*>(.*?)</link>', block, re.S):
            names = []
            for mem in re.findall(r"<member>(.*?)</member>", inner, re.S) or [inner]:
                nick, user = xml_tag(mem, "nickname"), xml_tag(mem, "username")
                names.append(nick or (self.display_name(user) if user else ""))
            links[name] = "、".join(x for x in names if x)
        return _SYS_TPL_RE.sub(lambda m: links.get(m.group(1), ""), tpl)

    def _finish_system(self, s: str) -> str:
        s = _WXID_RE.sub(lambda m: self.display_name(m.group(1)) or m.group(1), s or "")
        s = re.sub(r"[ \t　]+", " ", s.replace("\n", " ")).strip()
        s = re.sub(r"(?<=[一-鿿])\s+(?=[一-鿿])", "", s)     # 去掉中文之间多余的空格
        return s[:300]

    def _fill(self, m: dict, text: str, packed: bytes, chat: str, names: dict) -> None:
        mtype, sub = m["type"], m["subtype"]
        prefix, body = self._group_prefix(text)
        if prefix and chat.endswith("@chatroom"):
            sender = prefix
            m["sender_name"] = self.display_name(sender)
            m["is_send"] = sender == self.self_wxid
        md5s = protobuf_hex_strings(packed) if packed else []
        m["md5s"] = md5s

        if mtype == 1:
            m["kind"], m["text"] = "text", body
        elif mtype == 3:
            m["kind"] = "image"
            xml_md5 = xml_attr(body, "md5") or xml_attr(body, "cdnthumbmd5")
            m["md5s"] = ([xml_md5] if MD5_RE.fullmatch(xml_md5 or "") else []) + md5s
            m["text"] = "[图片]"
        elif mtype == 34:
            m["kind"] = "voice"
            m["duration"] = round(int(xml_attr(body, "voicelength") or 0) / 1000, 1)
            m["transcript"] = voice_transcript(packed)
            m["text"] = f"[语音] {m['duration']:.0f}″" + (f"  {m['transcript']}" if m["transcript"] else "")
        elif mtype == 42:
            m["kind"] = "card"
            m["text"] = "[名片] " + xml_attr(text, "nickname")
        elif mtype == 43:
            m["kind"] = "video"
            m["duration"] = int(xml_attr(body, "playlength") or 0)
            m["md5s"] = md5s + ([xml_attr(body, "md5")] if MD5_RE.fullmatch(xml_attr(body, "md5") or "") else [])
            m["text"] = f"[视频] {m['duration']}″"
        elif mtype == 47:
            m["kind"] = "emoji"
            m["md5s"] = ([xml_attr(text, "md5")] if xml_attr(text, "md5") else []) + md5s
            m["text"] = "[表情]"
        elif mtype == 48:
            m["kind"] = "location"
            m["text"] = "[位置] " + (xml_attr(text, "poiname") or xml_attr(text, "label"))
        elif mtype == 49:
            self._fill_app(m, body, md5s)
        elif mtype == 35:
            m["kind"] = "mail"
            m["text"] = "[邮件] " + " ".join(x for x in (xml_tag(text, "subject"), xml_tag(text, "sender"), xml_tag(text, "digest")) if x)
        elif mtype == 50:
            m["kind"] = "call"
            m["text"] = "[音视频通话] " + (xml_tag(text, "msg") or _untag(text))
            m["duration"] = int(xml_attr(text, "duration") or 0) // 1000
        elif mtype == 10000 or mtype == 10002:
            m["kind"] = "system"
            m["text"] = self._system_text(body)
        else:
            m["text"] = _untag(body)[:200]

    def _fill_app(self, m: dict, xml: str, md5s: list[str]) -> None:
        block = xml_block(xml, "appmsg") or xml
        ref = xml_block(block, "refermsg")
        # 引用消息里也有一组 <type>/<title>（被引用内容的），先剔除再读取本条消息的字段
        app = block.replace(ref, "", 1) if ref else block
        aType = xml_tag(app, "type") or str(m["subtype"])
        if "<" not in block.lstrip()[:5]:
            m["kind"], m["text"] = "text", _untag(block)
            return
        title, des = xml_tag(app, "title"), xml_tag(app, "des")
        m["title"], m["des"] = title, des
        m["url"] = xml_tag(app, "url")
        m["app_type"] = aType
        if aType in ("6", "74"):
            m["kind"] = "file"
            m["file_name"] = title
            m["file_size"] = int(xml_tag(app, "totallen") or xml_tag(xml_block(app, "appattach") or "", "totallen") or 0)
            m["text"] = f"[文件] {title}" + (f" ({human_size(m['file_size'])})" if m["file_size"] else "")
        elif aType == "57" or ref:
            m["kind"] = "quote"
            m["quote"] = {"name": xml_tag(ref, "displayname"), "content": summarize_content(xml_block(ref, "content")),
                          "type": xml_tag(ref, "type")}
            m["text"] = title
        elif aType == "8":
            m["kind"] = "gif"
            attach = xml_block(app, "appattach") or ""
            # 新版微信把 md5 放在 <appattach><emoticonmd5> 标签里，旧版是 emoticonmd5="..." 属性
            g = xml_tag(attach, "emoticonmd5") or xml_tag(app, "emoticonmd5") or xml_attr(attach, "emoticonmd5") \
                or xml_attr(app, "emoticonmd5") or xml_attr(app, "md5") or xml_tag(app, "md5")
            m["md5s"] = ([g] if MD5_RE.fullmatch(g or "") else []) + md5s
            m["text"] = "[动图]"
        elif aType == "2000":
            pay = xml_block(app, "wcpayinfo")
            m["kind"] = "transfer"
            m["amount"] = xml_tag(pay, "feedesc") or xml_tag(pay, "title")
            m["memo"] = xml_tag(pay, "pay_memo")
            # paysubtype：1=发起转账 3=已收款 4=已退还
            m["pay_status"] = {"3": "已收款", "4": "已退还"}.get(xml_tag(pay, "paysubtype"), "")
            m["text"] = "[转账] " + " ".join(x for x in (m["amount"], m["pay_status"], m["memo"]) if x)
        elif aType == "2001":
            m["kind"] = "redpacket"
            pay = xml_block(app, "wcpayinfo") or xml
            m["amount"] = xml_tag(pay, "feedesc")
            m["greeting"] = xml_tag(pay, "receivertitle") or xml_tag(pay, "sendertitle") or des or title
            m["text"] = "[红包] " + (m["greeting"] or "")
        elif aType == "19":
            m["kind"] = "record"
            items = [(_untag(xml_tag(b, "datadesc") or xml_tag(b, "datatitle")), xml_attr(b, "datatype"))
                     for b in re.findall(r"<dataitem\b[^>]*>.*?</dataitem>", xml_block(xml, "recordinfo") or xml, re.S)]
            m["items"] = [t for t, _k in items if t][:50]
            m["text"] = "[聊天记录] " + title
        elif aType == "62":
            m["kind"] = "pat"
            m["text"] = "[拍一拍] " + title
        elif aType == "51" or xml_block(app, "finderFeed") or xml_block(app, "finderLive"):
            m["kind"] = "channel"
            m["text"] = "[视频号] " + (title or des)
        elif aType == "17":
            m["kind"] = "system"
            m["text"] = title or "[位置共享]"
        elif aType in ("33", "36", "30") or xml_block(app, "weappinfo"):
            m["kind"] = "miniapp"
            m["text"] = "[小程序] " + (title or des)
        elif aType == "3":
            m["kind"] = "music"
            m["text"] = "[音乐] " + title
        elif aType in ("5", "4", "0", "1") or (title or des):
            m["kind"] = "link" if m["url"] else "app"
            m["thumb"] = xml_tag(app, "thumburl") or xml_tag(app, "cdnthumburl")
            m["source"] = xml_tag(xml_block(app, "appinfo") or "", "appname")
            m["text"] = title or des or "[链接]"
        else:
            m["text"] = "[应用消息] " + (title or des or m["url"] or f"类型 {aType}")

    # ---- 语音数据 ----
    def voice_wav(self, username: str, local_id: int, create_time: int) -> bytes | None:
        for db in self.voice_dbs:
            try:
                conn = _connect(db, binary=True)
                try:
                    row = conn.execute("SELECT rowid FROM Name2Id WHERE user_name=?", (username,)).fetchone()
                    if not row:
                        continue
                    rows = conn.execute(
                        "SELECT voice_data FROM VoiceInfo WHERE chat_name_id=? AND local_id=? AND create_time=? "
                        "ORDER BY data_index", (row[0], local_id, create_time)).fetchall()
                finally:
                    conn.close()
            except sqlite3.Error:
                continue
            chunks = [_as_bytes(r[0]) for r in rows if r[0]]
            if chunks:
                from .media import silk_to_wav

                return silk_to_wav(chunks)
        return None
