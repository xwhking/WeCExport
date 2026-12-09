"""本地 Web 服务：只监听 127.0.0.1，浏览器打开后即可查看 / 导出 / 解密。"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import time
import urllib.parse
import uuid
import zlib
from html import escape as _esc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, exporter, imagekey, jobs, resolve, service
from .store import Store, avatar_cache_dir, fetch_avatar, fmt_time, resolve_base, self_profile

mimetypes.add_type("image/webp", ".webp")


class App:
    """应用状态：账号列表、Store 缓存、当前账号。"""

    def __init__(self):
        self.lock = threading.RLock()
        self._stores: dict[str, Store] = {}
        self._profiles: dict[tuple[str, str], tuple[tuple, dict]] = {}

    # ---- 配置 ----
    def cfg(self) -> dict:
        return config.load()

    def save_cfg(self, cfg: dict) -> None:
        config.save(cfg)

    def data_root(self) -> str:
        return self.cfg().get("data_root") or ""

    def set_data_root(self, path: str) -> dict:
        path = os.path.normpath(path) if path else ""
        if path and not os.path.isdir(path):
            raise ValueError("目录不存在")
        cfg = self.cfg()
        cfg["data_root"] = path
        self.save_cfg(cfg)
        with self.lock:
            self._stores.clear()
        return self.status()

    # ---- 账号 ----
    def accounts(self) -> list[dict]:
        cfg = self.cfg()
        out, seen = [], set()
        root = cfg.get("data_root") or ""
        if root and os.path.isdir(root):
            for name in sorted(os.listdir(root)):
                p = os.path.join(root, name, "db_storage")
                if name.startswith("wxid_") and os.path.isdir(p):
                    out.append(self._account(cfg, name, "wechat", p, os.path.join(root, name)))
                    seen.add(name)
        for name, entry in (cfg.get("accounts") or {}).items():
            if name in seen or not isinstance(entry, dict):
                continue
            db_dir = normalize_db_dir(entry.get("db_dir") or "")
            if not os.path.isdir(db_dir):
                continue
            out.append(self._account(cfg, name, "imported", db_dir, entry.get("media_dir") or ""))
        return out

    def _account(self, cfg: dict, name: str, kind: str, db_dir: str, media_dir: str) -> dict:
        entry = (cfg.get("accounts") or {}).get(name) or {}
        dec_dir = entry.get("decrypted_dir") or (service.decrypted_dir_of(name) if kind == "wechat" else db_dir)
        media_dir = entry.get("media_dir") or media_dir
        keys = service.load_saved(name)
        decrypted = os.path.exists(os.path.join(dec_dir, "session", "session.db"))
        prof = self.profile(name, dec_dir) if decrypted else {"avatar": None, "nickname": "", "url": ""}
        return {
            "name": name, "type": kind, "db_dir": db_dir, "media_dir": media_dir,
            "decrypted_dir": dec_dir,
            "decrypted": decrypted,
            "has_key": bool(keys.get("db_keys")),
            "image_key": bool(keys.get("image_aes")),
            "media_exists": bool(media_dir) and os.path.isdir(media_dir),
            "nickname": prof["nickname"],
            "has_avatar": bool(prof["avatar"] or prof.get("url")),
        }

    def profile(self, name: str, dec_dir: str) -> dict:
        """号主自己的头像与昵称。数据库文件没变就复用上次的结果，不重复读。"""
        base = resolve_base(dec_dir)
        sig = tuple(_mtime(os.path.join(base, sub, f)) for sub, f in
                    (("head_image", "head_image.db"), ("contact", "contact.db")))
        key = (name, base)
        hit = self._profiles.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        prof = self_profile(dec_dir, name)
        self._profiles[key] = (sig, prof)
        return prof

    def store(self, name: str) -> Store:
        with self.lock:
            st = self._stores.get(name)
            key_sig = None
            if st is not None:
                key_sig = (st.media.xor_key, st.media.aes_key) if st.media else None
            info = next((a for a in self.accounts() if a["name"] == name), None)
            if info is None:
                raise ValueError(f"未找到账号 {name}")
            if st is None or st.decrypted_dir != info["decrypted_dir"] or \
                    (st.media is None and info["media_exists"]) or \
                    (st.media and st.media.media_dir != info["media_dir"]):
                st = Store(name, info["decrypted_dir"], info["media_dir"] if info["media_exists"] else None)
                self._stores[name] = st
            if st.media:
                keys = service.load_saved(name)
                want = (keys.get("image_xor"), keys.get("image_aes") or "")
                if (st.media.xor_key, st.media.aes_key) != want:
                    st.media.set_keys(*want)
            return st

    def select_account(self, name: str) -> dict:
        st = self.store(name)
        if not st.ok:
            raise ValueError("该账号还没有解密后的数据库，请先在“数据与解密”页解密")
        cfg = self.cfg()
        cfg["last_account"] = name
        self.save_cfg(cfg)
        return {"name": name, "self_wxid": st.self_wxid, "sessions": st.session_count()}

    def import_decrypted(self, path: str) -> dict:
        """导入一个已经解密的数据库目录（本软件或 wcdb_key_tool / 参考项目生成的）。"""
        path = os.path.normpath(path)
        base = normalize_db_dir(path)
        if not os.path.exists(os.path.join(base, "session", "session.db")):
            raise ValueError("该目录下没有 session/session.db（请选择解密输出目录）")
        name = os.path.basename(path.rstrip("\\/")) or "imported"
        if not name.startswith("wxid_"):
            st = Store(name, base, None)
            name = st.self_wxid or f"imported_{uuid.uuid4().hex[:6]}"
        cfg = self.cfg()
        accounts = cfg.setdefault("accounts", {})
        accounts[name] = {"type": "imported", "db_dir": base, "source_dir": path,
                          "media_dir": (accounts.get(name) or {}).get("media_dir", "")}
        if not accounts[name]["media_dir"]:
            guess = os.path.join(self.data_root(), name)
            accounts[name]["media_dir"] = guess if os.path.isdir(guess) else ""
        self.save_cfg(cfg)
        with self.lock:
            self._stores.pop(name, None)
        return next(a for a in self.accounts() if a["name"] == name)

    def update_account(self, name: str, media_dir: str | None = None) -> dict:
        cfg = self.cfg()
        entry = cfg.setdefault("accounts", {}).setdefault(name, {})
        entry.setdefault("type", "wechat")
        if media_dir is not None:
            entry["media_dir"] = os.path.normpath(media_dir) if media_dir else ""
        self.save_cfg(cfg)
        with self.lock:
            self._stores.pop(name, None)
        return next(a for a in self.accounts() if a["name"] == name)

    # ---- 任务 ----
    def status(self) -> dict:
        cfg = self.cfg()
        accounts = self.accounts()
        last = cfg.get("last_account") or ""
        if last and not any(a["name"] == last for a in accounts):
            last = ""
        if not last:
            ready = [a for a in accounts if a["decrypted"]]
            last = ready[0]["name"] if ready else (accounts[0]["name"] if accounts else "")
        return {"data_root": cfg.get("data_root") or "", "export_dir": cfg.get("export_dir") or "",
                "accounts": accounts, "last_account": last, "app_dir": config.APP_DIR}

    def decrypt(self, name: str, manual_key: str = "", force_scan: bool = False) -> dict:
        info = next((a for a in self.accounts() if a["name"] == name), None)
        if info is None:
            raise ValueError(f"未找到账号 {name}")
        if not os.path.exists(os.path.join(info["db_dir"], "session", "session.db")):
            raise ValueError("数据库目录不正确（没有 session/session.db）")
        if force_scan and not manual_key:
            service.save_key_result(name, db_keys={})
        with self.lock:
            self._stores.pop(name, None)

        def run():
            res = service.run_decrypt(name, info["db_dir"], info["decrypted_dir"], manual_key)
            with self.lock:
                self._stores.pop(name, None)
            if res.get("db_ok"):
                st = self.store(name)
                res["sessions"] = st.session_count() if st.ok else 0
            return res

        return jobs.start("decrypt", run)

    def image_key_job(self, name: str, manual_xor: int | None = None, manual_aes: str = "") -> dict:
        info = next((a for a in self.accounts() if a["name"] == name), None)
        if info is None:
            raise ValueError(f"未找到账号 {name}")
        media_dir = info["media_dir"]

        def run():
            if manual_aes:
                return service.run_image_key(name, media_dir, (manual_xor, manual_aes))
            return service.run_image_key(name, media_dir)

        return jobs.start("imagekey", run)

    def export_job(self, body: dict) -> dict:
        # 已有导出在跑：不重复启动，直接把正在跑的任务返回给前端（前端据此锁定按钮）
        if jobs.is_running("export"):
            snap = jobs.latest("export") or {"status": "none", "logs": []}
            snap["reused"] = True
            return snap
        name = body.get("name") or self.status()["last_account"]
        info = next((a for a in self.accounts() if a["name"] == name), None)
        if info is None:
            raise ValueError(f"未找到账号 {name}")
        if not info["decrypted"]:
            raise ValueError("该账号还没有解密后的数据库，请先到“数据与解密”页解密")
        st = self.store(name)
        fmt = (body.get("format") or "html").lower()
        if fmt not in exporter.FORMATS:
            raise ValueError(f"不支持的导出格式：{fmt}（可选 html / json / txt）")
        with_media = bool(body.get("with_media", True))
        start = _date(body.get("start"))
        end = _date(body.get("end"), end=True)
        if start and end and start > end:
            raise ValueError("开始日期不能晚于结束日期")
        out_dir = os.path.normpath(body.get("out_dir") or self.cfg().get("export_dir") or
                                   os.path.join(config.APP_DIR, "export"))
        if os.path.isfile(out_dir):
            raise ValueError("保存位置是一个文件，请填写文件夹路径")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except OSError as e:
            raise ValueError(f"无法创建保存目录 {out_dir}：{e}") from e
        if body.get("all"):
            chats = [s["username"] for s in st.sessions(limit=100000)]
        else:
            chats = [c for c in body.get("chats") or [] if c]

        if not chats:
            raise ValueError("请先勾选要导出的会话，或勾选“全部会话”")

        def run():
            res = exporter.export_chats(st, chats, fmt, start, end, with_media, out_dir)
            if not body.get("all") and len(chats) <= 50:
                res["names"] = {c: st.display_name(c) for c in chats}
            return res

        return jobs.start("export", run)


def normalize_db_dir(path: str) -> str:
    """兼容两种目录层级：<目录>/session/session.db 与 <目录>/db_storage/session/session.db。"""
    if path and not os.path.exists(os.path.join(path, "session", "session.db")) and \
            os.path.exists(os.path.join(path, "db_storage", "session", "session.db")):
        return os.path.join(path, "db_storage")
    return path


def _mtime(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _date(value: str | None, end: bool = False) -> int:
    if not value:
        return 0
    try:
        t = time.strptime(value[:10], "%Y-%m-%d")
    except ValueError:
        return 0
    stamp = int(time.mktime(t))
    return stamp + 86399 if end else stamp


STATE = App()


def app_state() -> App:
    return STATE


def service_media_dir(name: str) -> str | None:
    try:
        return next(a["media_dir"] for a in STATE.accounts() if a["name"] == name)
    except StopIteration:
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "WeChatViewer"

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    # ---- 工具 ----
    def _json(self, obj, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, data: bytes, ctype: str, download: str = "", cache: str = "max-age=3600") -> None:
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if download:
            quoted = urllib.parse.quote(download)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _query(self) -> dict:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        return {k: v[0] for k, v in qs.items()}

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return {}

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802
        try:
            self._route("GET")
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                self._json({"error": str(e)}, 500 if not isinstance(e, FileNotFoundError) else 404)
            except OSError:
                pass

    def do_POST(self):  # noqa: N802
        try:
            self._route("POST")
        except BrokenPipeError:
            pass
        except Exception as e:  # noqa: BLE001
            try:
                # 参数/校验类错误按 400 返回，前端直接把 error 文案提示给用户
                self._json({"error": str(e)}, 400 if isinstance(e, ValueError) else 500)
            except OSError:
                pass

    def _route(self, method: str) -> None:
        path = urllib.parse.urlsplit(self.path).path
        if method == "GET" and not path.startswith("/api/"):
            return self._static(path)
        q = self._query()
        app = STATE
        if method == "GET" and path == "/api/status":
            return self._json(app.status())
        if method == "POST" and path == "/api/data_root":
            return self._json(app.set_data_root(self._body().get("path", "")))
        if method == "POST" and path == "/api/decrypt/start":
            b = self._body()
            return self._json(app.decrypt(b.get("name", ""), b.get("key", ""), bool(b.get("rescan"))))
        if method == "POST" and path == "/api/imagekey/start":
            b = self._body()
            xor = b.get("xor")
            return self._json(app.image_key_job(b.get("name", ""), int(xor, 0) if xor not in (None, "") else None,
                                               b.get("aes", "")))
        for kind in ("decrypt", "imagekey", "export"):
            if method == "GET" and path == f"/api/{kind}/status":
                job = jobs.latest(kind)
                return self._json(job or {"status": "none", "logs": []})
        if method == "POST" and path == "/api/export/start":
            return self._json(app.export_job(self._body()))
        if method == "POST" and path == "/api/account/select":
            return self._json(app.select_account(self._body().get("name", "")))
        if method == "POST" and path == "/api/import":
            return self._json(app.import_decrypted(self._body().get("path", "")))
        if method == "POST" and path == "/api/account/update":
            b = self._body()
            return self._json(app.update_account(b.get("name", ""), b.get("media_dir")))
        if method == "POST" and path == "/api/open_folder":
            return self._json(self._open_folder(self._body().get("path", "")))
        if method == "GET" and path == "/api/health":
            return self._json({"ok": True})
        if method == "GET" and path == "/api/account_avatar":
            # 账号自己的头像：不需要已解密也能调用（没解密时给占位图）
            return self._account_avatar(q.get("name", ""))
        # 以下接口需要已解密的账号
        name = q.get("name") or app.status()["last_account"]
        st = app.store(name)
        if not st.ok:
            return self._json({"error": "该账号还没有解密后的数据库，请先在“数据与解密”页解密"}, 400)
        if method == "GET" and path == "/api/sessions":
            offset = int(q.get("offset", 0))
            sessions = st.sessions(q.get("q", ""), int(q.get("limit", 500)), offset, q.get("kind", ""))
            if q.get("count") in ("1", "true"):   # 带上每个会话的消息条数（较慢，导出页分两步加载）
                for s in sessions:
                    s["count"] = st.message_count(s["username"])
            # kinds：每个大类（单聊 / 群聊 / 公众号 / 企业微信 / 其他）各有多少个会话
            return self._json({"sessions": sessions, "total": st.session_count(), "kinds": st.kind_counts()})
        if method == "GET" and path == "/api/session_counts":
            # 单独返回每个会话的消息条数：会话多时较慢，所以不和列表一起返回，前端拿到后再填进列表
            counts = {}
            for s in st.sessions(limit=100000):
                counts[s["username"]] = st.message_count(s["username"])
            return self._json({"counts": counts})
        if method == "GET" and path == "/api/messages":
            chat = resolve.detoken(q.get("chat", ""))
            limit = min(int(q.get("limit", 60)), 200)
            # before / after 是游标（"库序号:毫秒时间:行号"），at 是时间点（秒）；每次只取一页
            msgs = st.messages(chat, q.get("before", ""), limit,
                               int(q.get("at", 0) or 0), q.get("after", ""))
            for m in msgs:
                # 媒体信息随消息一起返回，页面不必再为每张图片单独请求一次
                m["media"] = resolve.resolve(st, chat, m)
                m.pop("raw", None)
                m.pop("md5s", None)
            return self._json({"messages": msgs, "count": st.message_count(chat)})
        if method == "GET" and path == "/api/days":
            chat = resolve.detoken(q.get("chat", ""))
            days, pending = st.days(chat, float(q.get("wait", 2.0) or 2.0))
            return self._json({"days": days, "pending": pending, "self_wxid": st.self_wxid})
        if method == "GET" and path == "/api/emoticon":
            return self._emoticon(st, q)
        if method == "GET" and path == "/api/msgmedia":
            chat = resolve.detoken(q.get("chat", ""))
            got = st.row_by_cur(chat, q.get("cur", ""))
            if not got:
                return self._json({"error": "消息不存在"}, 404)
            row, seg = got
            msg = st.parse_message(chat, row, st._names(seg["db"]), st.self_wxid)
            msg["cur"] = q.get("cur", "")
            return self._json(resolve.resolve(st, chat, msg))
        if method == "GET" and path == "/api/avatar":
            data = st.avatar(q.get("u", ""))
            if data:
                return self._bytes(data, "image/png" if data[:4] == b"\x89PNG" else "image/jpeg")
            # 本地头像库和联网地址都没有：用显示名的首字符生成占位图，至少能看出是哪个账号
            return self._bytes(_letter_avatar(st.display_name(q.get("u", "")) or q.get("u", "")),
                                "image/svg+xml", cache="max-age=60")
        if method == "GET" and path == "/api/media":
            if not st.media:
                raise ValueError("未找到媒体目录")
            rel = resolve.detoken(q.get("rel", ""))
            fb = resolve.detoken(q["fallback"]) if q.get("fallback") else None
            if q.get("image") == "1":
                data, ext = st.media.image_bytes(rel, fb)
            else:
                data, ext = st.media.resolve_path(rel)
                if ext not in ("jpg", "png", "gif", "webp", "mp4") and fb:
                    data, ext = st.media.resolve_path(fb)
            if ext == "mp4" and os.path.getsize(st.media.abs(rel)) > 2_000_000:
                return self._send_video(st.media.abs(rel))   # 视频支持拖动进度条
            return self._bytes(data, _mime(ext))
        if method == "GET" and path == "/api/voice":
            chat = resolve.detoken(q.get("chat", ""))
            cur = q.get("cur", "")
            got = st.row_by_cur(chat, cur) if cur else None
            if got:
                local_id, create_time = int(got[0][0]), int(got[0][3] or 0)
            else:                                   # 兼容旧链接：只有 id 和时间
                local_id, create_time = int(q.get("id", 0)), int(q.get("t", 0))
            wav = st.voice_wav(chat, local_id, create_time)
            if not wav:
                return self._json({"error": "本地没有这段语音"}, 404)
            return self._bytes(wav, "audio/wav")
        if method == "GET" and path == "/api/file":
            if not st.media:
                raise ValueError("未找到媒体目录")
            rel = resolve.detoken(q.get("rel", ""))
            with open(st.media.abs(rel), "rb") as f:
                data = f.read()
            return self._bytes(data, "application/octet-stream", os.path.basename(rel))
        return self._json({"error": "接口不存在"}, 404)

    # ---- 账号头像 ----
    def _account_avatar(self, name: str) -> None:
        info = next((a for a in STATE.accounts() if a["name"] == name), None)
        prof = STATE.profile(name, info["decrypted_dir"]) if info else {"avatar": None, "url": ""}
        data = prof["avatar"] or (fetch_avatar(prof.get("url", ""), avatar_cache_dir()) if prof.get("url") else None)
        if data:
            # 不缓存：账号刚解密完时头像会从占位图变成真实头像
            return self._bytes(data, "image/png" if data[:4] == b"\x89PNG" else "image/jpeg", cache="no-store")
        return self._bytes(_letter_avatar(name), "image/svg+xml", cache="no-store")

    # ---- 表情 ----
    def _emoticon(self, st, q: dict) -> None:
        """表情图片：已缓存就直接返回；没缓存则启动后台下载，并让页面稍后再来取。"""
        from .emoticon import Emoticons

        emos = getattr(st, "_emoticons", None)
        if emos is None:
            emos = st._emoticons = Emoticons(store=st)
        md5 = (q.get("md5") or "").lower()
        if not re.fullmatch(r"[0-9a-f]{32}", md5):
            return self._json({"error": "md5 无效"}, 404)
        hit = emos.cached(md5)
        if not hit:
            chat = resolve.detoken(q.get("chat", ""))
            got = st.row_by_cur(chat, q.get("cur", ""))
            raw = ""
            if got:
                from .store import decode_text

                raw = decode_text(got[0][5], got[0][8])
            emos.fetch_async(md5, raw)
            return self._json({"status": "loading"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", _mime(hit[1]))
        self.send_header("Content-Length", str(len(hit[0])))
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(hit[0])

    def _send_video(self, path: str) -> None:
        """按浏览器的 Range 请求分段发送视频（拖动进度条时必需）。"""
        size = os.path.getsize(path)
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
        partial = False
        if m and (m.group(1) or m.group(2)):
            partial = True
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(size - int(m.group(2)), 0)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read(end - start + 1)
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(chunk)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "max-age=3600")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        self.wfile.write(chunk)

    def _open_folder(self, path: str) -> dict:
        if not path or not os.path.isdir(path):
            raise ValueError("目录不存在")
        os.startfile(path)  # noqa: S606
        return {"ok": True}

    def _static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        if not re.fullmatch(r"[\w.\-/]+", rel) or ".." in rel:
            return self._bytes(b"not found", "text/plain")
        full = config.resource_dir(*rel.split("/"))
        if not os.path.isfile(full):
            return self._bytes(b"not found", "text/plain")
        with open(full, "rb") as f:
            data = f.read()
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}.get(os.path.splitext(full)[1], "application/octet-stream")
        # 页面脚本 / 样式不走缓存：文件很小，且升级后要立刻生效
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def _mime(ext: str) -> str:
    from .media import mime_of

    return mime_of(ext)


_PLACEHOLDER_AVATAR = (b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" '
                      b'rx="6" fill="#c9c9c9"/><text x="32" y="42" font-size="30" text-anchor="middle" '
                      b'fill="#fff" font-family="sans-serif">W</text></svg>')


def _letter_avatar(name: str) -> bytes:
    """没有头像时的占位图：按账号名取一个固定颜色，中间放一个字符，方便区分是哪几个账号。"""
    text = (name or "").strip()
    body = text[5:] if text.lower().startswith("wxid_") else text   # 账号名都是 wxid_ 开头，取后面更有区分度
    ch = (body[:1] or text[:1] or "?").upper()
    hue = zlib.crc32(text.encode("utf-8")) % 360 if text else 0
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64">'
           f'<rect width="64" height="64" rx="8" fill="hsl({hue},52%,52%)"/>'
           f'<text x="32" y="43" font-size="30" text-anchor="middle" fill="#fff" '
           f'font-family="sans-serif">{_esc(ch)}</text></svg>')
    return svg.encode("utf-8")


def serve(port: int = 0, open_browser: bool = True) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"WeChatViewer 已启动：{url}  （关闭此窗口即退出）", flush=True)
    if open_browser:
        import webbrowser

        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    threading.Thread(target=_warm_up, daemon=True, name="warmup").start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


def _warm_up() -> None:
    """启动后在后台先把上次查看的账号准备好（媒体索引约 1 秒），打开第一个会话就不用等。"""
    try:
        name = config.load().get("last_account") or ""
        st = STATE.store(name) if name else None
        if st and st.ok:
            st.self_wxid
            if st.media:
                st.media.index.ensure()
    except Exception:  # noqa: BLE001 —— 预热失败不影响使用，打开会话时会再加载
        pass
