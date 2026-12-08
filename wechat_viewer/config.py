"""配置文件读写。所有持久化数据都放在软件目录下的 data/ 里。"""
from __future__ import annotations

import json
import os
import sys

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(APP_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")

DEFAULTS: dict = {
    "data_root": "",      # 微信数据根目录（xwechat_files）
    "last_account": "",
    "export_dir": os.path.join(APP_DIR, "export"),
    "accounts": {},       # name -> {type: wechat|imported, db_dir, media_dir, image_xor, image_aes}
}


def _dir() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)


def _default_root() -> str:
    try:
        from .wcdb import auto_detect_data_root

        return auto_detect_data_root() or ""
    except Exception:
        return ""


def load() -> dict:
    _dir()
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            cfg.update(loaded)
    except (OSError, ValueError):
        pass
    cfg.setdefault("data_root", "")
    if not cfg["data_root"]:
        cfg["data_root"] = _default_root()
        save(cfg)
    return cfg


def save(cfg: dict) -> None:
    _dir()
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)


def decrypted_dir(name: str) -> str:
    """软件自己解密出的数据库目录（结构与微信的 db_storage 一致）。"""
    return os.path.join(DATA_DIR, "decrypted", name)


def cache_dir(*parts: str) -> str:
    p = os.path.join(DATA_DIR, "cache", *parts)
    os.makedirs(p, exist_ok=True)
    return p


def resource_dir(*parts: str) -> str:
    if getattr(sys, "frozen", False):
        base = os.path.join(os.path.dirname(sys.executable), "web")
    else:
        base = os.path.join(APP_DIR, "web")
    return os.path.join(base, *parts)
