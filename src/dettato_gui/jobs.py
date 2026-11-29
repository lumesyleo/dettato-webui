"""后台任务中心：任务在服务端跑，页面只是观众。

原来的做法是「页面持有任务」——工作线程往这个页面的 queue 里塞事件，
页面一关，queue 就没人消费，重开一个新页面什么都不知道。现在翻过来：

    任务 → JobManager（进程级单例）→ 事件带序号存档 → 任意页面按游标拉取

带来三个直接效果：
  - 关掉浏览器、刷新、换设备打开，任务照跑，重新进来接着看；
  - 同一台机器开多个标签页，看到的是同一个进度；
  - 服务重启后，上次没跑完的任务会被标成「已中断」，并把日志尾巴留在页面上。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .logging_setup import get
from .paths import state_dir

log = get("engine")

STATE_FILE = "jobs.json"
LOG_CAP = 1200
EVENT_CAP = 1500
SAVE_INTERVAL = 3.0


@dataclass
class Job:
    id: str
    kind: str                    # transcribe / action / update
    title: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    status: str = "running"      # running / done / failed / cancelled / stopped / interrupted
    message: str = ""
    progress: dict = field(default_factory=lambda: {
        "overall": 0.0, "overall_text": "准备中", "current": 0.0, "current_text": "",
    })
    meta: dict = field(default_factory=dict)
    results: list = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)
    hard: Callable[[], object] | None = None
    events: deque = field(default_factory=lambda: deque(maxlen=EVENT_CAP))
    seq: int = 0
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    _last_save: float = field(default=0.0, repr=False)

    # ---------- 事件 ----------
    def _push(self, kind: str, **data) -> None:
        with self._lock:
            self.seq += 1
            self.events.append({"seq": self.seq, "kind": kind, **data})

    def emit(self, kind: str, payload) -> None:
        """工作线程调用的统一出口。异常一律吞掉——任务本身比一条事件重要。"""
        try:
            if kind == "log":
                self._push("log", text=str(payload))
            elif kind == "progress":
                data = dict(payload or {})
                with self._lock:
                    self.progress = {
                        "overall": float(data.get("overall", self.progress["overall"]) or 0.0),
                        "overall_text": str(data.get("overall_text") or self.progress["overall_text"]),
                        "current": float(data.get("current", self.progress["current"]) or 0.0),
                        "current_text": str(data.get("current_text") or self.progress["current_text"]),
                    }
                    snap = dict(self.progress)
                self._push("progress", **snap)
            elif kind == "stage":
                label, frac = payload
                with self._lock:
                    self.progress["current"] = max(0.0, min(1.0, float(frac)))
                    self.progress["current_text"] = str(label)
                    if self.progress.get("overall", 0) <= 0.0:
                        self.progress["overall_text"] = str(label)
                    snap = dict(self.progress)
                self._push("progress", **snap)
            elif kind == "result":
                with self._lock:
                    self.results.append(payload)
                self._push("result", payload=payload)
            elif kind == "file_error":
                self._push("log", text=f"文件失败：{payload}")
            elif kind == "batch_done":
                pass  # 收尾统一由 Manager 负责
            else:
                self._push("log", text=f"{payload}")
            self._maybe_save()
        except Exception:
            log.debug("推送事件失败", exc_info=True)

    def _maybe_save(self) -> None:
        now = time.time()
        if now - self._last_save < SAVE_INTERVAL:
            return
        self._last_save = now
        persist(self)

    # ---------- 快照 ----------
    def state(self) -> dict:
        with self._lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "title": self.title,
                "status": self.status,
                "started": self.started,
                "finished": self.finished,
                "message": self.message,
                "progress": dict(self.progress),
                "meta": dict(self.meta),
                "results": len(self.results),
                "running": self.status == "running",
                "first_seq": self.events[0]["seq"] if self.events else self.seq,
                "last_seq": self.seq,
            }

    def events_since(self, since: int) -> list[dict]:
        with self._lock:
            return [e for e in self.events if e["seq"] > since]


# ---------------------------------------------------------------- 持久化
def _state_path() -> Path:
    return state_dir() / STATE_FILE


def persist(job: Job) -> None:
    """把任务摘要写盘，服务重启后还知道上次干到哪、为什么断。"""
    try:
        logs = [e.get("text", "") for e in job.events if e.get("kind") == "log"][-300:]
        data = {
            "saved": time.time(),
            "job": {
                "id": job.id, "kind": job.kind, "title": job.title,
                "status": job.status, "started": job.started, "finished": job.finished,
                "message": job.message, "progress": job.progress, "meta": job.meta,
                "results": len(job.results), "logs": logs,
            },
        }
        path = _state_path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        log.debug("任务快照写盘失败", exc_info=True)


def load_last() -> dict | None:
    """读取上次的任务摘要；当时还在跑的，改判为 interrupted。"""
    path = _state_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        job = data.get("job") or {}
        if not job.get("id"):
            return None
        if job.get("status") == "running":
            job["status"] = "interrupted"
            job["message"] = "程序上次退出时这个任务还没跑完，无法从中途恢复"
            data["job"] = job
            try:
                path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
        return data
    except Exception:
        log.debug("读取任务快照失败", exc_info=True)
        return None


# ---------------------------------------------------------------- 管理器
class Manager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._order: deque[str] = deque(maxlen=20)
        self._current: Job | None = None
        self.last_interrupted: dict | None = None
        prev = load_last()
        if prev and (prev.get("job") or {}).get("status") == "interrupted":
            self.last_interrupted = prev["job"]
            log.warning("上次有任务未完成：%s", prev["job"].get("title"))

    # ---------- 查询 ----------
    def running(self) -> Job | None:
        with self._lock:
            if self._current and self._current.status == "running":
                return self._current
            return None

    def get(self, job_id: str | None) -> Job | None:
        if not job_id:
            return None
        with self._lock:
            return self._jobs.get(job_id)

    def latest(self) -> Job | None:
        with self._lock:
            if self._current is not None:
                return self._current
            for jid in reversed(self._order):
                job = self._jobs.get(jid)
                if job is not None:
                    return job
        return None

    def events_since(self, job_id: str | None, since: int) -> dict:
        job = self.get(job_id) or self.latest()
        if job is None:
            return {"job": None, "events": [], "reset": False,
                    "interrupted": self.last_interrupted}
        state = job.state()
        events = job.events_since(since)
        return {
            "job": state,
            "events": events,
            # 游标比现有最早事件还旧，说明中间被裁掉了，让页面重建
            "reset": bool(since and since + 1 < state["first_seq"]),
            "interrupted": self.last_interrupted if not self.running() else None,
        }

    def dismiss_interrupted(self) -> None:
        self.last_interrupted = None

    # ---------- 启动 ----------
    def start(
        self,
        kind: str,
        title: str,
        fn: Callable[[Callable, threading.Event], object],
        hard: Callable[[], object] | None = None,
        meta: dict | None = None,
    ) -> Job | None:
        with self._lock:
            if self.running() is not None:
                return None
            job = Job(id=uuid.uuid4().hex[:8], kind=kind, title=title, meta=dict(meta or {}))
            job.hard = hard
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._current = job
            self.last_interrupted = None
        log.info("任务开始 [%s] %s", job.id, title)
        threading.Thread(target=self._run, args=(job, fn), daemon=True,
                         name=f"job-{kind}-{job.id}").start()
        return job

    def _run(self, job: Job, fn) -> None:
        try:
            result = fn(job.emit, job.cancel)
            if job.status == "running":
                if result is False:
                    job.status = "failed"
                elif job.cancel.is_set():
                    job.status = "cancelled"
                else:
                    job.status = "done"
        except BaseException as exc:  # noqa: BLE001  强制停止用的是 BaseException
            from .engine import HardStop

            if isinstance(exc, HardStop):
                job.status = "stopped"
                job.message = "已强制停止"
            elif isinstance(exc, (KeyboardInterrupt, SystemExit)):
                job.status = "cancelled"
            else:
                job.status = "failed"
                job.message = str(exc) or type(exc).__name__
                log.error("任务失败 [%s]：%s", job.id, job.message)
                log.debug("任务异常回溯", exc_info=True)
                job.emit("log", f"[异常] {traceback.format_exc(limit=3).strip().splitlines()[-1]}")
        finally:
            job.finished = time.time()
            if job.status == "running":
                job.status = "done"
            if job.status == "done":
                with job._lock:
                    job.progress = {
                        "overall": 1.0, "overall_text": job.progress.get("overall_text") or "完成",
                        "current": 1.0, "current_text": job.progress.get("current_text") or "完成",
                    }
                    job._push("progress", **job.progress)
            with job._lock:
                job._push("done", status=job.status, message=job.message,
                          results=len(job.results),
                          elapsed=job.finished - job.started)
            persist(job)
            log.info("任务结束 [%s] %s · %.1fs", job.id, job.status, job.finished - job.started)

    # ---------- 停止 ----------
    def cancel(self, job_id: str | None = None, hard: bool = False) -> bool:
        job = self.get(job_id) or self.running()
        if job is None or job.status != "running":
            return False
        job.cancel.set()
        if hard and job.hard is not None:
            try:
                job.hard()
            except Exception:
                log.exception("强制停止回调失败")
        return True

    def shutdown(self) -> int:
        """进程退出：能强停就强停，否则 Ctrl+C 要等一次完整推理。"""
        job = self.running()
        if job is None:
            return 0
        job.status = "interrupted"
        job.message = "程序退出，任务中断"
        job.cancel.set()
        if job.hard is not None:
            try:
                job.hard()
            except Exception:
                log.exception("退出时强制停止失败")
        with job._lock:
            job._push("done", status=job.status, message=job.message,
                      results=len(job.results), elapsed=time.time() - job.started)
        persist(job)
        log.warning("退出时中断任务 [%s] %s", job.id, job.title)
        return 1


_MANAGER: Manager | None = None
_MANAGER_LOCK = threading.Lock()


def manager() -> Manager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = Manager()
        return _MANAGER
