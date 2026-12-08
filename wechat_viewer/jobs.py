"""后台任务：解密 / 图片密钥 / 导出都在线程里跑，日志按任务暂存供前端轮询。"""
from __future__ import annotations

import copy
import threading
import time
import uuid
from typing import Callable

_lock = threading.RLock()
_jobs: dict[str, dict] = {}
_current: dict[str, str] = {}  # kind -> job_id
MAX_LOGS = 4000  # 单个任务最多保留的日志条数，超出后丢弃最早的


def _emit(job_id: str, level: str, msg: str) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["logs"].append({"t": level, "m": msg, "ts": time.time()})
            if len(job["logs"]) > MAX_LOGS:
                del job["logs"][: len(job["logs"]) - MAX_LOGS]


def log(msg: str = "", level: str = "i") -> None:
    """供各模块调用：输出到当前线程所属任务的日志。level: i 普通 / h 小节 / ok 成功 / w 警告 / e 错误。"""
    _emit(threading.current_thread().name, level, msg)


def _run(job_id: str, kind: str, fn: Callable, on_done: Callable | None) -> None:
    threading.current_thread().name = job_id
    try:
        result = fn()
        with _lock:
            _jobs[job_id].update(status="done", result=result, progress=1.0, finished_at=time.time())
        _emit(job_id, "ok", "—— 任务完成 ——")
        if on_done:
            on_done(True, result)
    except Exception as e:  # noqa: BLE001
        _emit(job_id, "e", f"—— 任务失败：{e} ——")
        with _lock:
            _jobs[job_id].update(status="error", error=str(e), finished_at=time.time())
        if on_done:
            on_done(False, str(e))
    finally:
        with _lock:
            _jobs[job_id]["finished"] = True
            # 不从 _current 移除：前端轮询状态时需要能看到最后结束的任务
            _prune(kind)


def _prune(kind: str) -> None:
    """每种任务只保留最近 5 个，避免长时间运行内存无限增长。"""
    old = [jid for jid, j in _jobs.items() if j["kind"] == kind and jid != _current.get(kind)]
    for jid in old[:-4]:
        _jobs.pop(jid, None)


def is_running(kind: str) -> bool:
    with _lock:
        cur = _current.get(kind)
        return bool(cur) and _jobs[cur]["status"] == "running"


def start(kind: str, fn: Callable, on_done: Callable | None = None) -> dict:
    """启动一个 kind 类型的任务；同类任务运行中则不重复启动，直接返回正在运行的任务（reused=True）。"""
    with _lock:
        cur = _current.get(kind)
        if cur and _jobs[cur]["status"] == "running":
            snap = _snapshot(cur)
            snap["reused"] = True
            return snap
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {"id": job_id, "kind": kind, "status": "running", "logs": [], "result": None, "error": None,
                         "progress": 0.0, "progress_text": "", "stats": {}, "started": time.time(), "finished_at": None}
        _current[kind] = job_id
    t = threading.Thread(target=_run, args=(job_id, kind, fn, on_done), daemon=True, name=job_id)
    t.start()
    snap = _snapshot(job_id)
    snap["reused"] = False
    return snap


def progress(fraction: float, text: str = "", stats: dict | None = None) -> None:
    """上报进度。fraction 0~1；text 是当前步骤；stats 是给前端展示的计数器（如已处理/总条数）。"""
    job_id = threading.current_thread().name
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["progress"] = max(0.0, min(1.0, fraction))
            if text:
                job["progress_text"] = text
            if stats is not None:
                job["stats"] = dict(stats)


def latest(kind: str) -> dict | None:
    with _lock:
        job_id = _current.get(kind)
        if not job_id:
            return None
        return _snapshot(job_id)


def _snapshot(job_id: str) -> dict:
    with _lock:
        job = _jobs[job_id]
        # 深拷贝：线程池里正在追加日志时，别的请求不能同时序列化同一个列表
        snap = copy.deepcopy({k: v for k, v in job.items()})
    end = snap.get("finished_at") or time.time()
    snap["elapsed"] = max(0.0, end - snap.get("started", end))
    return snap
