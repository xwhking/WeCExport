"""解密流程（在后台任务里运行）。"""
from __future__ import annotations

import os
import time

from . import config, imagekey, jobs, wcdb


def key_store_path(name: str) -> str:
    return os.path.join(config.DATA_DIR, "keys", f"{name}.json")


# 解密模块的日志统一走后台任务日志，前端可以实时看到进度
wcdb.LogFn = lambda msg="": jobs.log(msg)


def load_saved(name: str) -> dict:
    return wcdb.load_keys_file(key_store_path(name))


def save_saved(name: str, data: dict) -> None:
    wcdb.save_json(key_store_path(name), data)


def save_key_result(name: str, db_keys: dict | None = None, image: tuple | None = None) -> dict:
    saved = load_saved(name)
    if db_keys is not None:
        saved["db_keys"] = dict(db_keys)
    if image:
        saved["image_xor"], saved["image_aes"] = int(image[0]), image[1]
    save_saved(name, saved)
    return saved


def run_decrypt(name: str, db_dir: str, out_dir: str, manual_key: str = "", want_image_key: bool = True) -> dict:
    """提取密钥并解密 name 账号的全部数据库到 out_dir。"""
    t0 = time.time()
    jobs.log(f"开始解密：{name}")
    jobs.log(f"数据库目录：{db_dir}")
    jobs.progress(0.005, "正在准备…")
    saved = load_saved(name)
    keys: dict[str, str] = {}
    if manual_key:
        jobs.log("[*] 使用手动输入的密钥验证…")
        jobs.progress(0.01, "正在验证密钥…")
        keys = wcdb.verify_manual_key(manual_key, db_dir)
    else:
        if saved.get("db_keys"):
            jobs.log(f"[*] 使用已保存的密钥（{len(saved['db_keys'])} 个 salt）")
            keys = dict(saved["db_keys"])
        else:
            jobs.log("[*] 扫描微信进程内存提取数据库密钥…")
            jobs.progress(0.01, "正在扫描微信进程内存提取密钥…")
            keys = wcdb.scan_memory_keys(db_dir)
    save_key_result(name, db_keys=keys)

    db_files, salt_to_dbs = wcdb.collect_db_files(db_dir)
    # 过滤掉不需要的大文件，节省时间：全文索引库对查看/导出无用
    skip_prefix = ("message/message_fts.db", "message\\message_fts.db")
    targets = [x for x in db_files if x[0] not in skip_prefix]
    skipped = len(db_files) - len(targets)
    if skipped:
        jobs.log(f"[信息] 跳过 {skipped} 个全文索引库（查看/导出不需要）")

    ok = fail = 0
    total_size = sum(t[2] for t in targets) or 1
    done_size = 0
    n_targets = len(targets) or 1
    os.makedirs(out_dir, exist_ok=True)
    for i, (rel, path, size, salt, _page1) in enumerate(targets, 1):
        enc_hex = keys.get(salt)
        if not enc_hex:
            jobs.log(f"  [跳过] {rel}（无对应密钥）")
            fail += 1
            done_size += size
            jobs.progress(min(0.999, done_size / total_size), f"[{i}/{n_targets}] {rel}")
            continue

        def on_progress(done_pages: int, total_pages: int, _rel=rel, _i=i, _size=size) -> None:
            """按已处理的页数折算成整体进度：进度条是一点点往前走的，不是一个文件跳一次。"""
            frac = (done_size + _size * (done_pages / max(1, total_pages))) / total_size
            jobs.progress(min(0.999, max(0.0, frac)), f"[{_i}/{n_targets}] {_rel}")

        try:
            if wcdb.decrypt_database(path, os.path.join(out_dir, rel), bytes.fromhex(enc_hex), on_progress):
                ok += 1
            else:
                fail += 1
        except Exception as e:  # noqa: BLE001
            jobs.log(f"  [失败] {rel}: {e}")
            fail += 1
        done_size += size
        jobs.progress(min(0.999, done_size / total_size), f"[{i}/{n_targets}] {rel}")
    jobs.progress(0.999, "数据库已处理完，正在收尾…")
    jobs.log(f"数据库解密完成：成功 {ok}，失败/跳过 {fail}，用时 {time.time() - t0:.1f}s")

    result = {"db_ok": ok, "db_fail": fail, "image_key": False, "out_dir": out_dir}
    if want_image_key and ok:
        jobs.progress(0.999, "正在获取图片密钥…")
        result.update(run_image_key(name, media_dir_of(name)))
    return result


def media_dir_of(name: str) -> str | None:
    """账号对应的微信原始数据目录（图片/视频/文件都在这里）。"""
    from .server import app_state  # 延迟导入，避免循环依赖

    return next((a["media_dir"] for a in app_state().accounts() if a["name"] == name), None)


def decrypted_dir_of(name: str) -> str:
    return config.decrypted_dir(name)


def run_image_key(name: str, media_dir: str | None, manual: tuple[int, str] | None = None) -> dict:
    if not media_dir or not os.path.isdir(media_dir):
        jobs.log("[图片密钥] 未找到媒体目录，跳过")
        return {"image_key": False}
    if manual:
        templates = imagekey.find_templates(media_dir)
        if templates and not imagekey.verify_pair(manual[0], manual[1], templates):
            raise ValueError("手动输入的图片密钥未通过校验（与本地加密图片不匹配）")
        save_key_result(name, image=manual)
        jobs.log("[图片密钥] 已保存手动输入的图片密钥")
        return {"image_key": True}
    found = imagekey.resolve(media_dir)
    if found:
        save_key_result(name, image=found)
        return {"image_key": True}
    return {"image_key": False}
