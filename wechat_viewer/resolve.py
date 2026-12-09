"""把一条消息对应到媒体：图片 / 视频 / 文件 / 表情 / 语音。

返回的描述里每项都是“前端和导出都能直接用”的形式：
    image  本地图片 {hd, thumb, w, h}        video  本地视频 {mp4, poster, w, h}
    emoji  表情 {md5, url}（联网获取）       file   文件 {rel, name, size}      voice  语音 {url}
    missing 找不到时的简短原因
"""
from __future__ import annotations

import base64
import hashlib
import os
import time

from .media import MediaResolver


def token(rel: str) -> str:
    return base64.urlsafe_b64encode(rel.encode("utf-8")).decode("ascii")


def detoken(value: str) -> str:
    value = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8")


def month_of(ts: int) -> str:
    return time.strftime("%Y-%m", time.localtime(int(ts or 0)))


def _image_variants(rels: list[tuple[str, str]]) -> dict:
    out = {"hd": None, "thumb": None}
    for rel, variant in rels:
        if variant in ("h", "hd") and not out["hd"]:
            out["hd"] = rel
        elif variant == "t" and not out["thumb"]:
            out["thumb"] = rel
        elif variant == "o":
            out["hd"] = out["hd"] or rel
            out["thumb"] = out["thumb"] or rel
    return out


def _fallback_image(res: MediaResolver, chat: str, md5: str, ts: int):
    """索引未命中时，按微信的固定目录规则直接探测。"""
    base = os.path.join(res.media_dir, "msg", "attach", hashlib.md5(chat.encode()).hexdigest(), month_of(ts), "Img")
    hits = []
    for suffix, variant in (("_h.dat", "h"), (".dat", "o"), ("_t.dat", "t")):
        p = os.path.join(base, md5 + suffix)
        if os.path.exists(p):
            hits.append((os.path.relpath(p, res.media_dir).replace("\\", "/"), variant))
    return _image_variants(hits)


def _emoji_readable(store, image: dict) -> bool:
    """表情缓存（cache/月份/Emoticon/）是无扩展名的加密文件，只有本身就是图片或 .dat 的才能解码。"""
    from . import imagekey

    for rel in (image.get("hd"), image.get("thumb")):
        if not rel:
            continue
        path = store.media.abs(detoken(rel))
        try:
            with open(path, "rb") as f:
                head = f.read(16)
        except OSError:
            continue
        if imagekey.detect_image_type(head) or head[:6] in (imagekey.V1_MAGIC, imagekey.V2_MAGIC) \
                or rel.lower().endswith(".dat"):
            return True
    return False


def _local_image(store, chat: str, md5s: list[str], ts: int) -> dict | None:
    res = store.media
    hit = res.index.image(md5s)
    if hit and (hit["hd"] or hit["thumb"]):
        return {"hd": token(hit["hd"]) if hit["hd"] else None, "thumb": token(hit["thumb"] or hit["hd"])}
    for md5 in md5s[:2]:
        fb = _fallback_image(res, chat, md5, ts)
        if fb["hd"] or fb["thumb"]:
            return {"hd": token(fb["hd"]) if fb["hd"] else None, "thumb": token(fb["thumb"] or fb["hd"])}
    return None


def resolve(store, chat: str, msg: dict, online: bool = True) -> dict:
    """返回媒体描述。online=True 时，本地解不开的表情会改为联网获取。"""
    out: dict = {}
    kind = msg.get("kind")
    if kind not in ("image", "gif", "emoji", "video", "voice", "file"):
        return out
    if kind == "voice":
        cur = msg.get("cur") or str(msg.get("id", 0))
        out["voice"] = {"url": f"/api/voice?name={store.name}&chat={token(chat)}&cur={cur}&id={msg['id']}&t={msg['time']}"}
        return out
    res = store.media
    if res is None:
        out["missing"] = "未找到微信的媒体目录（图片/视频/文件需要原始数据目录）"
        return out
    if kind in ("image", "gif", "emoji"):
        md5s = [m for m in msg.get("md5s") or [] if m]
        image = _local_image(store, chat, md5s, msg.get("time", 0))
        is_emoji = kind in ("emoji", "gif")
        if image and not (is_emoji and not _emoji_readable(store, image)):
            w, h = (res.dims(detoken(image["hd"] or image["thumb"])) or (None, None))
            image.update(w=w, h=h)
            out["image"] = image
        elif is_emoji:
            # 本地是加密缓存：改为联网获取。没有 md5 就无从下载，只显示“[表情]”
            md5 = next((m for m in md5s if len(m) == 32), "")
            if md5 and online:
                cur = msg.get("cur") or str(msg.get("id", 0))
                out["emoji"] = {"md5": md5, "url": f"/api/emoticon?name={store.name}&chat={token(chat)}"
                                                    f"&cur={cur}&id={msg['id']}&md5={md5}"}
            else:
                out["missing"] = ""
        else:
            out["missing"] = "本地没有这张图片（未下载、已清理，或不是这台电脑上的聊天）"
    elif kind == "video":
        hit = res.index.video(list(msg.get("md5s") or []))
        if hit and hit.get("mp4"):
            poster = token(hit["thumb"]) if hit.get("thumb") else None
            w, h = (res.dims(detoken(poster)) or (None, None)) if poster else (None, None)
            out["video"] = {"mp4": token(hit["mp4"]), "poster": poster, "w": w, "h": h}
        else:
            out["missing"] = "本地没有这个视频（未下载或已清理）"
    elif kind == "file":
        rel = res.index.file(msg.get("file_name") or "", msg.get("file_size"))
        if rel:
            out["file"] = {"rel": token(rel), "name": os.path.basename(rel), "size": msg.get("file_size")}
        else:
            out["missing"] = "本地没有这个文件（未下载或已清理）"
    return out


def emoji_file(store, chat: str, msg: dict) -> tuple[bytes, str] | None:
    """导出用：同步下载这条消息的表情，返回 (数据, 扩展名)。"""
    from .emoticon import Emoticons

    md5 = next((m for m in msg.get("md5s") or [] if len(m) == 32), "")
    if not md5:
        return None
    return Emoticons(store).fetch(md5, msg.get("raw") or "")
