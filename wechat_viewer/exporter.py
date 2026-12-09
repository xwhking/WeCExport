"""导出聊天记录：HTML（可直接打开、带图片/视频/语音）、JSON、TXT。"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import time

from . import jobs, resolve
from .media import image_dims
from .store import fmt_time, human_size

FORMATS = ("html", "json", "txt")


def safe_name(name: str, maxlen: int = 40) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", name or "").strip(" .")
    return (name or "未命名")[:maxlen]


def _esc(s) -> str:
    return html.escape(str(s if s is not None else ""))


class _Media:
    """把消息用到的媒体落盘到导出目录的 media/ 下。"""

    def __init__(self, store, chat: str, media_dir: str, enabled: bool):
        self.store, self.chat, self.dir, self.enabled = store, chat, media_dir, enabled
        self.avatars: dict[str, str] = {}
        self.stats = {"image": 0, "video": 0, "voice": 0, "file": 0, "missing": 0, "failed": 0}

    def avatar(self, username: str) -> str:
        if not self.enabled:
            return ""
        if username in self.avatars:
            return self.avatars[username]
        rel = ""
        try:
            data = self.store.avatar(username)
            if data:
                ext = "png" if data[:4] == b"\x89PNG" else "jpg"
                rel = self._write(f"avatar_{username[:40]}", ext, data)
        except Exception:  # noqa: BLE001
            rel = ""
        self.avatars[username] = rel
        return rel

    def _write(self, stem: str, ext: str, data: bytes) -> str:
        fname = f"{safe_name(stem, 60)}.{ext}"
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, fname), "wb") as f:
            f.write(data)
        return "media/" + fname

    def for_message(self, msg: dict, text_only: bool = False) -> dict:
        """返回 {image, video, voice, file, missing}，值为相对导出目录的路径。"""
        out: dict = {}
        kind = msg.get("kind")
        if kind not in ("image", "gif", "emoji", "video", "voice", "file"):
            return out
        # 同一个会话的消息分散在多个库里，各库的 local_id 会重复，文件名必须带上库序号
        key = str(msg.get("cur") or msg.get("id", 0)).replace(":", "_")
        try:
            info = resolve.resolve(self.store, self.chat, msg)
        except Exception as e:  # noqa: BLE001
            self.stats["failed"] += 1
            return {"missing": f"解析失败：{e}"}
        if "missing" in info:
            self.stats["missing"] += 1
            if kind in ("emoji", "gif") and not info["missing"]:
                info = {"missing": "这条表情没有可下载的地址"}
            return info
        if "emoji" in info:
            # 本地是加密缓存的表情：联网下载后放进导出目录（即使不导出图片/视频，表情也照常导出）
            try:
                got = resolve.emoji_file(self.store, self.chat, msg)
            except Exception as e:  # noqa: BLE001
                got = None
            if got:
                out["image"] = self._write(f"{key}_emoji", got[1], got[0])
                d = image_dims(got[0][:1_000_000])
                if d:
                    out["w"], out["h"] = d
                self.stats["emoji"] = self.stats.get("emoji", 0) + 1
            else:
                out["missing"] = "联网也没有取到这张表情"
                self.stats["missing"] += 1
            return out
        if not self.enabled:
            return out
        res = self.store.media
        try:
            if "image" in info:
                data, ext = res.image_bytes(resolve.detoken(info["image"]["hd"]) if info["image"]["hd"] else None,
                                            resolve.detoken(info["image"]["thumb"]))
                out["image"] = self._write(f"{key}_img", ext, data)
                d = image_dims(data[:1_000_000])
                if d:
                    out["w"], out["h"] = d
                self.stats["image"] += 1
            elif "video" in info:
                src = resolve.detoken(info["video"]["mp4"])
                dst = os.path.join(self.dir, f"{key}_video{os.path.splitext(src)[1] or '.mp4'}")
                os.makedirs(self.dir, exist_ok=True)
                shutil.copyfile(res.abs(src), dst)
                out["video"] = "media/" + os.path.basename(dst)
                if info["video"].get("poster"):
                    data, ext = res.resolve_path(resolve.detoken(info["video"]["poster"]))
                    out["poster"] = self._write(f"{key}_poster", ext, data)
                self.stats["video"] += 1
            elif "voice" in info:
                wav = self.store.voice_wav(self.chat, msg["id"], msg["time"])
                if wav:
                    out["voice"] = self._write(f"{key}_voice", "wav", wav)
                    self.stats["voice"] += 1
                else:
                    out["missing"] = "本地没有这段语音"
            elif "file" in info:
                src = resolve.detoken(info["file"]["rel"])
                dst = os.path.join(self.dir, f"{key}_file_{safe_name(os.path.basename(src), 80)}")
                os.makedirs(self.dir, exist_ok=True)
                shutil.copyfile(res.abs(src), dst)
                out["file"] = "media/" + os.path.basename(dst)
                self.stats["file"] += 1
        except Exception as e:  # noqa: BLE001
            self.stats["failed"] += 1
            out = {"missing": f"媒体读取/解码失败：{e}"}
        return out


CSS = """
html,body{overflow-x:hidden}
*{box-sizing:border-box}
body{margin:0;background:#f5f5f5;font:15px/1.6 "Microsoft YaHei","PingFang SC",sans-serif;color:#222}
.head{position:sticky;top:0;z-index:5;background:#ededed;border-bottom:1px solid #dcdcdc;padding:5px 20px 6px}
.head .h1{font-size:15px;font-weight:600}
.head small{font-weight:400;color:#888;margin-left:10px}
.nav{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:2px;font-size:13px}
.nav a.btn{background:#fff;border:1px solid #cfd4db;border-radius:6px;padding:1px 10px;color:#222;text-decoration:none}
.nav a.btn.off{opacity:.45;pointer-events:none}
.nav select{font:inherit;padding:1px 6px;border:1px solid #cfd4db;border-radius:6px;background:#fff;max-width:46vw}
.nav .pos{color:#888}
.wrap{width:100%;max-width:860px;margin:0 auto;padding:0 12px 40px}
.day{position:sticky;top:var(--head,52px);z-index:2;text-align:center;color:#999;font-size:12px;margin:6px 0;padding:4px 0;background:#f5f5f5}
.sys{text-align:center;color:#999;font-size:12px;margin:12px 0}
.row{display:flex;margin:12px 0;align-items:flex-start;gap:10px}
.row.me{flex-direction:row-reverse}
.row>div{flex:1 1 0;min-width:0}
.row.me>div{text-align:right}
.avatar{width:38px;height:38px;border-radius:5px;background:#ddd;flex:none;object-fit:cover}
.meta{font-size:12px;color:#888;margin-bottom:3px}
.bubble{display:inline-block;text-align:left;vertical-align:top;background:#fff;border-radius:5px;padding:8px 12px;min-width:0;max-width:min(100%,560px);max-height:60vh;overflow:auto;word-break:break-word;overflow-wrap:anywhere;white-space:pre-wrap;box-shadow:0 1px 1px rgba(0,0,0,.04)}
.row.me .bubble{background:#95ec69}
.bubble.media{padding:3px;line-height:0;max-height:none;overflow:visible}
.bubble img,.bubble video{display:block;max-width:100%;height:auto;border-radius:3px;background:#e8e8e8}
.bubble img{max-height:70vh}
.bubble video{max-width:360px;max-height:70vh;background:#000}
.bubble audio{display:block;width:300px;max-width:100%}
.bubble .quote{border-left:3px solid #b2b2b2;color:#666;padding-left:8px;margin-bottom:5px;font-size:13px;max-height:70px;overflow:hidden}
.bubble .card{min-width:0}
.bubble .card .t{font-weight:600}
.bubble .card .d{color:#666;font-size:13px}
.bubble a{color:#576b95;text-decoration:none}
.miss{color:#b26a00;font-size:13px}
.foot{max-width:860px;margin:30px auto 60px;color:#999;font-size:12px;text-align:center}
"""

PAGE_SIZE = 1200   # 每个网页文件放多少条消息；超长的会话拆成多个网页，浏览时不卡、不会出现大片空白


def _page_name(page: int) -> str:
    return "chat.html" if page <= 1 else f"chat_p{page}.html"


def _nav(name: str, page: int, pages: int, first: int, last: int, total: int) -> str:
    """页眉里的翻页条：上一页 / 选择任意一页 / 下一页，以及“当前在第几条”。"""
    opts = "".join(
        f'<option value="{_page_name(i)}"{" selected" if i == page else ""}>第 {i} / {pages} 页</option>'
        for i in range(1, pages + 1))
    prev_btn = f'<a class="btn" href="{_page_name(page - 1)}">上一页</a>' if page > 1 else '<a class="btn off">上一页</a>'
    next_btn = f'<a class="btn" href="{_page_name(page + 1)}">下一页</a>' if page < pages else '<a class="btn off">下一页</a>'
    sel = f'<select onchange="location.href=this.value" title="跳到某一页">{opts}</select>' if pages > 1 else ""
    return (f'<div class="nav">{prev_btn}{sel}{next_btn}'
            f'<span class="pos">第 {first}–{last} 条，共 {total} 条</span></div>')


def _bubble(msg: dict, media: dict) -> str:
    kind = msg.get("kind")
    text = msg.get("text") or ""
    if kind in ("image", "gif", "emoji"):
        if media.get("image"):
            size = f' width="{media["w"]}" height="{media["h"]}"' if media.get("w") and media.get("h") else ""
            return f'<img src="{_esc(media["image"])}" loading="lazy" decoding="async" alt="图片"{size}>'
        return f'<span class="miss">[{_esc("表情" if kind == "emoji" else "图片")}{(" · " + _esc(media["missing"])) if media.get("missing") else ""}]</span>'
    if kind == "video":
        if media.get("video"):
            poster = f' poster="{_esc(media["poster"])}"' if media.get("poster") else ""
            return f'<video src="{_esc(media["video"])}"{poster} controls preload="metadata"></video>'
        return f'<span class="miss">[视频 · {_esc(media.get("missing", "未导出"))}]</span>'
    if kind == "voice":
        sec = f"{msg.get('duration', 0):.0f}″"
        if media.get("voice"):
            body = f'<audio src="{_esc(media["voice"])}" controls preload="none"></audio>'
        else:
            body = f'<span class="miss">[语音 {sec} · {_esc(media.get("missing", "未导出"))}]</span>'
        if msg.get("transcript"):
            body += f'<div class="quote">{_esc(msg["transcript"])}</div>'
        return body
    if kind == "file":
        if media.get("file"):
            return f'<a href="{_esc(media["file"])}" download>📎 {_esc(msg.get("file_name") or text)}</a>'
        return f'<span class="miss">[{_esc(text)} · {_esc(media.get("missing", "未导出"))}]</span>'
    if kind == "quote":
        q = msg.get("quote") or {}
        return f'<div class="quote">{_esc(q.get("name", ""))}：{_esc(q.get("content", ""))}</div>{_esc(text)}'
    if kind == "link":
        parts = [f'<a href="{_esc(msg.get("url"))}" target="_blank" rel="noreferrer">{_esc(text)}</a>']
        if msg.get("des"):
            parts.append(f'<div class="d">{_esc(msg["des"])}</div>')
        if msg.get("source"):
            parts.append(f'<div class="d">{_esc(msg["source"])}</div>')
        return '<div class="card">' + "".join(parts) + "</div>"
    if kind == "record" and msg.get("items"):
        items = "".join(f"<div>· {_esc(i)}</div>" for i in msg["items"][:20])
        return f'{_esc(text)}<div class="quote">{items}</div>'
    return _esc(text)


def _plain(msg: dict, media: dict) -> str:
    kind = msg.get("kind")
    text = msg.get("text") or ""
    if kind == "quote":
        q = msg.get("quote") or {}
        return f"{text}  「引用 {q.get('name', '')}：{(q.get('content') or '')[:80]}」"
    if kind == "link":
        return f"{text} {msg.get('des') or ''} {msg.get('url') or ''}".strip()
    if kind == "record" and msg.get("items"):
        return text + " | " + " / ".join(msg["items"][:10])
    if media.get("missing"):
        return f"{text}（{media['missing']}）"
    return text


HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · 第 {page} / {pages} 页</title>
<style>{css}</style></head><body><div class="head"><div class="h1">{title}<small>{sub}</small></div>{nav}</div>
<div class="wrap">{body}</div><div class="foot">由 WeChatViewer 导出 · {count} 条消息 · {time}</div>
<script>{script}</script>
</body></html>"""

# 记住页眉高度（日期分隔条吸顶用）；Alt + ←/→ 翻页
SCRIPT = """(function(){var h=document.querySelector('.head');if(h)document.documentElement.style.setProperty('--head',h.offsetHeight+'px');
document.addEventListener('keydown',function(e){if(!e.altKey)return;var b=document.querySelectorAll('.nav a.btn');
if(e.key==='ArrowLeft'&&b[0]&&!b[0].classList.contains('off'))location.href=b[0].getAttribute('href');
if(e.key==='ArrowRight'&&b[1]&&!b[1].classList.contains('off'))location.href=b[1].getAttribute('href');});})();"""

INDEX = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title>
<style>{css}li{{margin:6px 0}}a{{color:#576b95}}</style></head><body><div class="wrap">
<h3>导出了 {n} 个会话，共 {count} 条消息</h3><ol>{items}</ol></div></body></html>"""


def _public(msg: dict) -> dict:
    d = {k: v for k, v in msg.items() if k not in ("raw", "md5s")}
    d["time_text"] = fmt_time(msg.get("time", 0))
    return d


def export_chats(store, chats: list[str], fmt: str, start: int, end: int, with_media: bool, out_root: str) -> dict:
    """fmt: html | json | txt。返回统计信息。"""
    if fmt not in FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    root = os.path.join(out_root, f"{store.name}_{stamp}")
    os.makedirs(root, exist_ok=True)
    total, index_items, all_media_stats = 0, [], {"image": 0, "video": 0, "voice": 0, "file": 0, "missing": 0, "failed": 0}
    names = {s["username"]: s["name"] for s in store.sessions(limit=100000)}

    def add_media(stats: dict) -> None:
        for k, v in stats.items():
            all_media_stats[k] = all_media_stats.get(k, 0) + v

    # 先数出每个会话要导出多少条消息：进度条按消息条数加权，导出大会话时也能平滑推进
    n_chats = len(chats)
    jobs.log(f"开始导出：{n_chats} 个会话，格式 {fmt.upper()}，{'含' if with_media else '不含'}媒体文件", "h")
    jobs.log(f"输出目录：{root}")
    plans = []
    for idx, chat in enumerate(chats, 1):
        name = names.get(chat) or store.display_name(chat)
        expect = store.range_count(chat, start, end)
        if expect <= 0:
            expect = store.message_count(chat)
        plans.append((chat, name, max(0, int(expect))))
        if idx % 20 == 0 or idx == n_chats:
            jobs.progress(0.0, f"正在统计要导出的消息条数…（{idx}/{n_chats}）",
                          {"done": 0, "total": 0, "chat": 0, "chats": n_chats})
    expect_all = sum(p[2] for p in plans)
    grand = expect_all or max(1, n_chats)
    jobs.log(f"统计完成：预计共 {expect_all} 条消息" + ("（按时间范围筛选后）" if start or end else ""))

    failed_chats: list[dict] = []
    done_before, last_report = 0, 0.0
    for i, (chat, name, expect) in enumerate(plans, 1):
        jobs.log(f"[{i}/{n_chats}] {name}：预计 {expect} 条消息，开始处理", "h")
        jobs.progress(done_before / grand, f"[{i}/{n_chats}] {name}",
                      {"done": done_before, "total": expect_all, "chat": i, "chats": n_chats})
        count = 0
        try:
            folder = os.path.join(root, f"{i:03d}_{safe_name(name)}")
            os.makedirs(folder, exist_ok=True)
            media = _Media(store, chat, os.path.join(folder, "media"), with_media)
            rows, txt_lines, records = [], [], []     # rows: [日期, 这条消息的 HTML]
            last_day = ""
            mark = max(250, (expect // 12) or 250)      # 每处理这么多条写一行日志，大会话导出时日志也在走
            next_mark = mark
            for msg in store.messages_range(chat, start, end):
                count += 1
                now = time.time()
                if count % 100 == 0 or now - last_report > 0.5:
                    last_report = now
                    jobs.progress(min(0.999, (done_before + count) / grand),
                                  f"[{i}/{n_chats}] {name}：已处理 {count}/{expect} 条",
                                  {"done": done_before + count, "total": expect_all, "chat": i, "chats": n_chats})
                if count >= next_mark:
                    jobs.log(f"  {name}：已处理 {count}/{expect} 条"
                             f"（{min(100, int(count * 100 / max(1, expect)))}%）")
                    next_mark += mark
                m = media.for_message(msg)
                if fmt == "json":
                    rec = _public(msg)
                    rec["chat"] = chat
                    rec["media"] = m
                    records.append(rec)
                if fmt == "txt":
                    who = msg.get("sender_name") or msg.get("sender") or ""
                    tag = "[我] " if msg.get("is_send") else ""
                    txt_lines.append(f"{fmt_time(msg['time'])} {tag}{who}：{_plain(msg, m)}")
                if fmt == "html":
                    day = time.strftime("%Y-%m-%d", time.localtime(msg["time"]))
                    if msg.get("kind") == "system":
                        rows.append([day, f'<div class="sys">{_esc(msg.get("text"))}</div>'])
                        last_day = day
                        continue
                    av = media.avatar(msg.get("sender") or chat)
                    av_html = f'<img class="avatar" src="{_esc(av)}">' if av else '<div class="avatar"></div>'
                    who = msg.get("sender_name") or msg.get("sender") or ""
                    if msg.get("is_send"):
                        who = "我"
                    clock = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(msg["time"]))
                    bubble = _bubble(msg, m)
                    is_media = bubble.startswith("<img") or bubble.startswith("<video")
                    head = f'<div class="day">{day}</div>' if day != last_day else ""
                    last_day = day
                    rows.append([day, head + (
                        f'<div class="row{" me" if msg.get("is_send") else ""}">{av_html}<div>'
                        f'<div class="meta">{_esc(who)} {clock}</div>'
                        f'<div class="bubble{" media" if is_media else ""}">{bubble}</div></div></div>')])
            sub = f"{count} 条消息" + (" · 含图片/视频/语音/文件" if with_media else "") + \
                  (" · 媒体缺失 " + str(media.stats["missing"]) if media.stats["missing"] else "")
            page_count = 1
            if fmt == "html":
                pages = [rows[k:k + PAGE_SIZE] for k in range(0, len(rows), PAGE_SIZE)] or [[]]
                page_count = len(pages)
                done = 0
                for p, chunk in enumerate(pages, 1):
                    first, last = done + 1, done + len(chunk)
                    done = last
                    body = "".join(html for _, html in chunk)
                    if chunk and not body.startswith('<div class="day">') and chunk[0][1].startswith('<div class="row'):
                        body = f'<div class="day">{chunk[0][0]}</div>' + body
                    body = body or '<div class="sys">该时间范围内没有消息</div>'
                    fname = _page_name(p)
                    with open(os.path.join(folder, fname), "w", encoding="utf-8") as f:
                        f.write(HTML.format(title=_esc(name), sub=_esc(sub), css=CSS, body=body, count=count,
                                            time=time.strftime("%Y-%m-%d %H:%M"), page=p, pages=len(pages),
                                            nav=_nav(name, p, len(pages), first, last, count), script=SCRIPT))
                    jobs.log(f"  已写入 {fname}（第 {first}–{last} 条）")
                pages_note = f" · 共 {len(pages)} 个网页" if len(pages) > 1 else ""
                index_items.append(f'<li><a href="{_esc(os.path.relpath(folder, root).replace(os.sep, "/"))}/chat.html">'
                                   f'{_esc(name)}</a> <small>{_esc(sub + pages_note)}</small></li>')
            elif fmt == "json":
                with open(os.path.join(folder, "messages.json"), "w", encoding="utf-8") as f:
                    json.dump({"chat": chat, "name": name, "count": count, "exported_at": stamp, "messages": records},
                              f, ensure_ascii=False, indent=1)
                index_items.append(f'<li><a href="{_esc(os.path.relpath(folder, root).replace(os.sep, "/"))}/messages.json">'
                                   f'{_esc(name)}</a> <small>{_esc(sub)}</small></li>')
                jobs.log("  已写入 messages.json")
            else:
                with open(os.path.join(folder, "messages.txt"), "w", encoding="utf-8") as f:
                    f.write("\n".join(txt_lines))
                index_items.append(f'<li><a href="{_esc(os.path.relpath(folder, root).replace(os.sep, "/"))}/messages.txt">'
                                   f'{_esc(name)}</a> <small>{_esc(sub)}</small></li>')
                jobs.log("  已写入 messages.txt")
            if not os.path.isdir(os.path.join(folder, "media")) or not os.listdir(os.path.join(folder, "media")):
                shutil.rmtree(os.path.join(folder, "media"), ignore_errors=True)
            total += count
            add_media(media.stats)
            st = media.stats
            parts = [f"{count} 条消息"]
            for key, label in (("image", "图片"), ("video", "视频"), ("voice", "语音"), ("file", "文件"), ("emoji", "表情")):
                if st.get(key):
                    parts.append(f"{label} {st[key]}")
            if st.get("missing"):
                parts.append(f"媒体缺失 {st['missing']}")
            if st.get("failed"):
                parts.append(f"处理失败 {st['failed']}")
            if page_count > 1:
                parts.append(f"{page_count} 个网页")
            jobs.log(f"[{i}/{n_chats}] {name} 完成：" + "、".join(parts), "ok")
        except Exception as e:  # noqa: BLE001  单个会话出错不影响其他会话
            failed_chats.append({"chat": chat, "name": name, "error": str(e)})
            jobs.log(f"[{i}/{n_chats}] {name} 导出失败：{e}", "e")
        done_before += max(expect, count)

    with open(os.path.join(root, "index.html"), "w", encoding="utf-8") as f:
        f.write(INDEX.format(title="微信聊天记录导出", css=CSS, n=len(chats), count=total, items="".join(index_items)))
    if failed_chats and not index_items:
        raise RuntimeError("所有会话都导出失败：" + failed_chats[0]["error"])
    jobs.progress(1.0, "完成", {"done": total, "total": expect_all, "chat": n_chats, "chats": n_chats})
    ok_n = n_chats - len(failed_chats)
    jobs.log(f"全部完成：{ok_n} 个会话，{total} 条消息" + (f"，{len(failed_chats)} 个会话失败" if failed_chats else ""), "ok")
    return {"dir": root, "index": os.path.join(root, "index.html"), "chats": n_chats, "messages": total,
            "format": fmt, "media": all_media_stats if with_media else {}, "failed_chats": failed_chats}
