"""可续传下载：Range 断点 + .part 落盘 + 字节级进度。

为什么不直接用 hf_hub_download：它内部用 tqdm 画进度，界面拿不到"当前文件下了
多少、总进度到哪"，而且失败重试会把进度清空。这里自己走 HTTP：

  - HEAD 拿 Content-Length，拿不到就按未知处理（用文件数兜底算总进度）
  - 有 .part 就带 Range 接着下；206 = 续上了，200 = 服务端不认，从头来
  - 每 256 KB 回调一次，界面据此画"总进度 + 当前任务"两条条

断点文件放在工作目录的 .cache/partial/ 下，文件名带原文件名的哈希前缀，
避免不同仓库的同名文件（都是 model.safetensors）互相串。
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .logging_setup import get
from .paths import download_tmp, human_size

log = get("weights")

CHUNK = 256 * 1024
UA = "dettato-studio/downloader"


@dataclass
class Task:
    url: str
    dest: Path
    label: str = ""
    size: int | None = None
    repo: str = ""

    @property
    def part(self) -> Path:
        key = hashlib.sha1(f"{self.repo}/{self.dest.name}".encode("utf-8")).hexdigest()[:10]
        return download_tmp() / f"{key}-{self.dest.name}.part"


@dataclass
class Progress:
    """一次进度回调的载荷。0-1 的小数，界面直接画条。"""

    overall: float = 0.0
    overall_text: str = ""
    current: float = 0.0
    current_text: str = ""
    speed: float = 0.0
    extra: dict = field(default_factory=dict)


def _request(url: str, method: str = "GET", headers: dict | None = None) -> urllib.request.Request:
    req = urllib.request.Request(url, method=method)
    req.add_header("User-Agent", UA)
    req.add_header("Accept-Encoding", "identity")  # 关掉压缩，Range 才对得上字节
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    return req


def probe_size(url: str, timeout: float = 15.0) -> int | None:
    """HEAD 拿文件大小；拿不到返回 None（不影响下载，只是总进度退化成按文件数算）。"""
    try:
        with urllib.request.urlopen(_request(url, "HEAD"), timeout=timeout) as resp:
            raw = resp.headers.get("Content-Length")
            return int(raw) if raw and raw.isdigit() else None
    except Exception as exc:  # noqa: BLE001
        log.debug("HEAD 失败 %s：%s", url, exc)
        return None


class _Speed:
    """滑动窗口测速，避免瞬时抖动让进度条上的速度乱跳。"""

    def __init__(self, window: float = 2.0) -> None:
        self.window = window
        self.samples: list[tuple[float, int]] = []

    def add(self, done: int) -> float:
        now = time.monotonic()
        self.samples.append((now, done))
        while len(self.samples) > 2 and now - self.samples[0][0] > self.window:
            self.samples.pop(0)
        t0, d0 = self.samples[0]
        dt = now - t0
        return (done - d0) / dt if dt > 0.2 else 0.0


def fetch(
    task: Task,
    report=None,
    cancel: threading.Event | None = None,
    timeout: float = 30.0,
    retries: int = 4,
    before: int = 0,
    overall_total: int | None = None,
    overall_base: int = 0,
    title: str = "",
) -> bool:
    """下载单个文件，返回是否成功。失败时 .part 保留，下次点击继续。

    report(Progress)：progress 里的 overall 由调用方给的 before/overall_total 推算，
    这样一批文件共用一条总进度条。
    """
    dest = task.dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = task.part
    part.parent.mkdir(parents=True, exist_ok=True)

    total = task.size
    if total is None:
        total = probe_size(task.url, timeout=min(timeout, 20))

    have = part.stat().st_size if part.exists() else 0
    if total is not None and have > total:
        part.unlink(missing_ok=True)
        have = 0
    if total is not None and have == total and have > 0:
        os.replace(part, dest)
        log.info("已有完整分片，直接落盘：%s", dest.name)

    speed = _Speed()
    last_emit = 0.0

    def emit(cur_done: int, force: bool = False) -> None:
        nonlocal last_emit
        if report is None:
            return
        now = time.monotonic()
        if not force and now - last_emit < 0.15:
            return
        last_emit = now
        bps = speed.add(cur_done)
        cur_frac = (cur_done / total) if total else 0.0
        if overall_total:
            done_all = overall_base + cur_done
            frac = min(1.0, done_all / overall_total)
            overall_text = f"{title} · {human_size(done_all)} / {human_size(overall_total)}"
        else:
            frac = 0.0
            overall_text = title
        cur_text = f"{task.label or dest.name} · {human_size(cur_done)}"
        if total:
            cur_text += f" / {human_size(total)}"
        if bps:
            cur_text += f" · {human_size(bps)}/s"
        report(Progress(
            overall=frac, overall_text=overall_text,
            current=min(1.0, cur_frac), current_text=cur_text, speed=bps,
        ))

    for attempt in range(1, max(1, retries) + 1):
        if cancel is not None and cancel.is_set():
            emit(have, force=True)
            return False
        try:
            headers = {"Range": f"bytes={have}-"} if have else {}
            with urllib.request.urlopen(_request(task.url, "GET", headers), timeout=timeout) as resp:
                mode = "ab"
                if resp.status == 200:
                    if have:
                        log.info("%s 不支持断点，从头下载", dest.name)
                        have = 0
                    mode = "wb"
                elif resp.status == 206:
                    cr = resp.headers.get("Content-Range") or ""
                    # bytes 1000-1999/61227952
                    m = cr.rpartition("/")[2].strip()
                    if m.isdigit():
                        total = int(m)
                else:
                    raise OSError(f"HTTP {resp.status}")

                t0 = time.monotonic()
                with open(part, mode) as fh:
                    while True:
                        if cancel is not None and cancel.is_set():
                            fh.flush()
                            emit(have, force=True)
                            log.info("下载已取消，保留断点：%s（%s）", dest.name, human_size(have))
                            return False
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        have += len(chunk)
                        emit(have)
                emit(have, force=True)

            if total is not None and have != total:
                raise OSError(f"文件不完整：{have}/{total}")
            if total is None and have == 0:
                raise OSError("下载到 0 字节")
            os.replace(part, dest)
            elapsed = max(0.001, time.monotonic() - t0)
            log.info("下载完成 %s · %s / %.1fs（%.1f MB/s）",
                     dest.name, human_size(have), elapsed, have / elapsed / 1048576)
            return True
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}：{exc}"
            log.warning("下载失败 %s（第 %d/%d 次）：%s", dest.name, attempt, retries, last)
            if cancel is not None and cancel.is_set():
                return False
            if attempt >= retries:
                return False
            wait = min(8.0, 2.0 ** (attempt - 1))
            if report is not None:
                report(Progress(
                    overall=0.0, overall_text=title,
                    current=0.0, current_text=f"{task.label or dest.name} · 失败，{wait:.0f}s 后重试：{last}",
                ))
            for _ in range(int(wait * 10)):
                if cancel is not None and cancel.is_set():
                    return False
                time.sleep(0.1)
            have = part.stat().st_size if part.exists() else 0
    return False


def fetch_many(
    tasks: list[Task],
    emit=None,
    cancel: threading.Event | None = None,
    timeout: float = 30.0,
    retries: int = 4,
    title: str = "下载",
) -> bool:
    """逐个下载，共用一条总进度条。返回是否全部成功。"""
    # 大小未知的先探一遍，否则总进度只能是 0
    for t in tasks:
        if t.size is None:
            t.size = probe_size(t.url, timeout=min(timeout, 20))
    known = [t.size for t in tasks]
    total = sum(s for s in known if s) if all(known) else None
    base = 0
    ok = True
    for i, task in enumerate(tasks, start=1):
        if cancel is not None and cancel.is_set():
            return False
        head = f"{title} {i}/{len(tasks)}"
        if emit is not None:
            emit({"overall": (base / total) if total else (i - 1) / max(1, len(tasks)),
                  "overall_text": f"{head} · {task.label or task.dest.name}",
                  "current": 0.0,
                  "current_text": f"{task.label or task.dest.name} · 准备中"})
        good = fetch(
            task, report=(lambda p, f=emit: f({"overall": p.overall, "overall_text": p.overall_text,
                                               "current": p.current, "current_text": p.current_text})),
            cancel=cancel, timeout=timeout, retries=retries,
            before=base, overall_total=total, overall_base=base, title=head,
        )
        if not good:
            ok = False
            break
        base += (task.size or 0)
        if emit is not None:
            fixed = base if total else i
            denom = total if total else len(tasks)
            emit({"overall": min(1.0, fixed / denom) if denom else 0.0,
                  "overall_text": f"{head} · 已完成",
                  "current": 1.0,
                  "current_text": f"{task.label or task.dest.name} · 完成"})
    return ok


def clear_partials() -> int:
    """删掉所有断点分片，返回释放的字节数。"""
    freed = 0
    root = download_tmp()
    for p in root.glob("*.part"):
        try:
            freed += p.stat().st_size
            p.unlink()
        except Exception:
            log.debug("删除分片失败：%s", p, exc_info=True)
    return freed


def partial_bytes() -> int:
    return sum(p.stat().st_size for p in download_tmp().glob("*.part") if p.is_file())
