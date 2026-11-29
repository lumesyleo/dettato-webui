"""权重管理：接管 Hugging Face 下载位置，改为按目录落地，并支持离线导入。

下载走 downloads.py 的 Range 断点通道：中断后点同一个按钮就是续传，
进度分"总进度 / 当前文件"两路回报给界面。
"""

from __future__ import annotations

import json
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from . import downloads
from .config import repo_dir
from .constants import DEFAULT_ENDPOINT, MODEL_FILES, REPO_LABELS, REPO_PARAMS, REPOS
from .logging_setup import get
from .paths import human_size

log = get("weights")

# 仓库里的说明文档与配图，只有几 MB，但对转写没用——不占用户的下载时间
_AUX_DIRS = {"figures", "docs", "images", "assets", ".github"}
_AUX_EXT = (".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")


def _is_aux(name: str) -> bool:
    low = name.lower()
    if low in (".gitattributes", ".gitignore"):
        return True
    if low.split("/", 1)[0] in _AUX_DIRS:
        return True
    return low.endswith(_AUX_EXT)


@dataclass
class RepoStatus:
    key: str
    repo: str
    label: str
    params: str
    path: Path
    present: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    size: int = 0

    @property
    def ok(self) -> bool:
        return not self.missing


def scan(root: Path) -> list[RepoStatus]:
    out: list[RepoStatus] = []
    for key, repo in REPOS.items():
        d = repo_dir(root, repo)
        present, missing, size = [], [], 0
        for f in MODEL_FILES:
            p = d / f
            if p.is_file():
                present.append(f)
                size += p.stat().st_size
            else:
                missing.append(f)
        # 顺带统计目录里其他文件（例如分词器配置），仅用于展示
        if d.is_dir():
            for p in d.rglob("*"):
                if p.is_file() and ".cache" not in p.parts and p.name not in MODEL_FILES:
                    size += p.stat().st_size
        out.append(RepoStatus(key, repo, REPO_LABELS[key], REPO_PARAMS[key], d, present, missing, size))
    return out


def summary_line(root: Path) -> str:
    sts = scan(root)
    ready = sum(1 for s in sts if s.ok)
    total = sum(s.size for s in sts)
    return f"{ready}/{len(sts)} 个模型就绪 · {human_size(total)}"


def _client(endpoint: str | None):
    from huggingface_hub import HfApi

    return HfApi(endpoint=endpoint or None)


def probe(endpoint: str | None, timeout: float = 8.0) -> dict:
    """探测下载源是否可用、延迟多少。返回 {ok, latency, detail, endpoint}。

    先探 /api/models（HF Hub 协议的标准路由，镜像一般都会代理），
    失败再退到 resolve 路由发一个 HEAD，只取响应头不下载正文。
    """
    base = (endpoint or DEFAULT_ENDPOINT).rstrip("/")
    repo = REPOS["transcriber"]
    api_url = f"{base}/api/models/{repo}"
    head_url = f"{base}/{repo}/resolve/main/{MODEL_FILES[0]}"
    log.info("探测下载源：%s", base)

    attempts = [(api_url, "GET"), (head_url, "HEAD")]
    last = ""
    for url, method in attempts:
        req = urllib.request.Request(url, method=method)
        req.add_header("User-Agent", "dettato-studio/probe")
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                elapsed = (time.perf_counter() - t0) * 1000
                if resp.status >= 400:
                    last = f"HTTP {resp.status}"
                    continue
                if method == "GET":
                    # 确认返回的确实是这个仓库的元数据
                    try:
                        data = json.loads(resp.read().decode("utf-8", "replace"))
                        if data.get("id") and repo.split("/")[-1] not in str(data.get("id")):
                            last = "返回内容不是该仓库"
                            continue
                    except Exception:
                        pass
                log.info("下载源可用：%s · %.0fms（%s）", base, elapsed, method)
                return {"ok": True, "latency": elapsed, "detail": f"{method} {url}", "endpoint": base}
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
        except urllib.error.URLError as exc:
            last = f"网络错误：{exc.reason}"
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}：{exc}"
        log.debug("探测失败 %s %s：%s", method, url, last)
    log.warning("下载源不可用：%s（%s）", base, last)
    return {"ok": False, "latency": None, "detail": last or "无响应", "endpoint": base}


def _resolve_url(endpoint: str | None, repo: str, name: str) -> str:
    base = (endpoint or DEFAULT_ENDPOINT).rstrip("/")
    return f"{base}/{repo}/resolve/main/{urllib.parse.quote(name, safe='/')}"


def build_plan(root: Path, endpoint: str | None, emit) -> list[downloads.Task]:
    """列出四个仓库要下载的文件（尽量带体积），跳过说明文档与配图。"""
    api = _client(endpoint)
    tasks: list[downloads.Task] = []
    for key, repo in REPOS.items():
        files: list[tuple[str, int | None]] = []
        try:
            info = api.model_info(repo, files_metadata=True)
            files = [(s.rfilename, s.size) for s in info.siblings]
        except Exception as exc:  # noqa: BLE001
            log.warning("读取 %s 的文件清单失败，退回 list_repo_files：%s", repo, exc)
            try:
                files = [(f, None) for f in api.list_repo_files(repo)]
            except Exception as exc2:  # noqa: BLE001
                log.error("列出 %s 失败：%s", repo, exc2)
                emit("log", f"[失败] 无法列出 {repo}：{exc2}")
                emit("log", "如果网络受限，可在设置里切换到 hf-mirror.com 镜像，或使用「从本地缓存导入」。")
                return []
        target = repo_dir(root, repo)
        picked = [(n, s) for n, s in files if not n.startswith(".") and not _is_aux(n)]
        size = sum(s or 0 for _, s in picked)
        emit("log", f"→ {REPO_LABELS[key]}  {repo}  {len(picked)} 个文件"
                    + (f" · {human_size(size)}" if size else ""))
        for name, size in picked:
            tasks.append(downloads.Task(
                url=_resolve_url(endpoint, repo, name),
                dest=target / name, label=name, size=size, repo=repo,
            ))
    return tasks


def download(
    root: Path,
    endpoint: str | None,
    emit,
    cancel=None,
    retries: int = 3,
    timeout: float = 30.0,
) -> bool:
    """把四个仓库的文件下载到 root/<repo-name>/，支持断点续传，全程回报双级进度。

    emit(kind, payload)：kind 为 'log' 或 'progress'。
    'progress' 的 payload 是 dict，含 overall / overall_text / current / current_text。
    已存在的完整文件直接跳过，所以中断后再次点击就是续传。
    """
    log.info("开始下载权重 → %s（endpoint=%s，重试 %d 次）", root, endpoint or "默认", retries)
    # 让本次下载立刻用上配置里的超时，而不是等下一次重启
    try:
        import huggingface_hub.constants as C

        C.HF_HUB_DOWNLOAD_TIMEOUT = int(timeout)
        C.HF_HUB_ETAG_TIMEOUT = int(timeout)
        os.environ["HF_HUB_DOWNLOAD_TIMEOUT"] = str(int(timeout))
        os.environ["HF_HUB_ETAG_TIMEOUT"] = str(int(timeout))
    except Exception:
        log.debug("同步 hub 超时常量失败", exc_info=True)

    if cancel is not None and cancel.is_set():
        emit("log", "已取消下载。")
        return False

    tasks = build_plan(root, endpoint, emit)
    if not tasks:
        return False

    total = sum(t.size or 0 for t in tasks)
    pending: list[downloads.Task] = []
    have = 0
    for t in tasks:
        if t.dest.is_file():
            actual = t.dest.stat().st_size
            if t.size is None or actual == t.size:
                have += actual
                continue
        pending.append(t)
    emit("log", f"共 {len(tasks)} 个文件 · {human_size(total) if total else '体积未知'}；"
                f"已有 {len(tasks) - len(pending)} 个，待下 {len(pending)} 个")

    if not pending:
        emit("progress", {"overall": 1.0, "overall_text": "权重已全部就绪",
                          "current": 1.0, "current_text": "无需下载"})
        log.info("权重已齐全，跳过下载（%s）", human_size(have))
        emit("log", "全部权重已就绪，没有需要下载的文件。")
        return True

    left = downloads.partial_bytes()
    if left:
        emit("log", f"发现 {human_size(left)} 未下完的分片，将接着上次的位置继续。")
        log.info("续传：已有分片 %s", human_size(left))

    ok = downloads.fetch_many(
        pending,
        emit=lambda d: emit("progress", d),
        cancel=cancel,
        timeout=timeout,
        retries=retries,
        title="下载权重",
    )

    still = [
        t for t in tasks
        if not t.dest.is_file() or (t.size is not None and t.dest.stat().st_size != t.size)
    ]
    if not ok or still:
        names = "、".join(t.label for t in still[:4]) + ("…" if len(still) > 4 else "")
        log.error("下载未完成：%d 个文件缺失或大小不符（%s）", len(still), names)
        emit("log", f"仍有 {len(still)} 个文件没下完（{names}）。"
                    "断点已保留，再次点「下载权重」会从断开处继续。")
        emit("progress", {"overall": 0.0, "overall_text": "下载未完成，可续传",
                          "current": 0.0, "current_text": "已保留断点"})
        return False

    emit("progress", {"overall": 1.0, "overall_text": "下载完成",
                      "current": 1.0, "current_text": "全部文件已落盘"})
    log.info("权重下载完成 · %d 个文件", len(tasks))
    emit("log", "全部权重已就绪。")
    return True


def candidate_caches() -> list[Path]:
    """可能存有 dettato 权重快照的缓存目录。

    HF_HOME 被接管到项目内之后，原本全局缓存里的旧权重就"看不见"了，
    所以这里把常见的几处都试一遍。
    """
    out: list[Path] = []
    env = os.environ.get("HF_HUB_CACHE")
    if env:
        out.append(Path(env))
    home = Path.home()
    out += [home / ".cache" / "huggingface" / "hub", home / ".cache" / "huggingface"]
    seen, uniq = set(), []
    for p in out:
        if p not in seen and p.exists():
            seen.add(p)
            uniq.append(p)
    return uniq


def _cached_snapshots(emit) -> dict[str, Path]:
    """扫描各缓存目录，返回 {repo_id: snapshot 目录}。

    不用 snapshot_download(local_files_only=True)：在 hub 2.x 上，local_dir 与
    离线模式组合时会误报「找不到缓存快照」，即使 refs/main 完整存在。
    这里直接读缓存索引再复制文件，结果确定。
    """
    from huggingface_hub import scan_cache_dir

    found: dict[str, Path] = {}
    for cache in candidate_caches():
        try:
            info = scan_cache_dir(cache)
        except Exception as exc:  # noqa: BLE001
            emit("log", f"跳过缓存 {cache}：{exc}")
            continue
        for repo in info.repos:
            if repo.repo_id in found or not repo.refs:
                continue
            ref = repo.refs.get("main") or next(iter(repo.refs.values()))
            if ref.snapshot_path.exists():
                found[repo.repo_id] = ref.snapshot_path
    return found


def import_from_cache(root: Path, endpoint: str | None, emit, cancel=None) -> bool:
    """把本机 Hugging Face 缓存里已有的快照复制到权重目录，不联网。"""
    caches = candidate_caches()
    if not caches:
        emit("log", "没有找到可用的 Hugging Face 缓存目录，请改用在线下载。")
        return False
    emit("log", "搜索缓存：" + " · ".join(str(c) for c in caches))

    snapshots = _cached_snapshots(emit)
    ok_all = True
    for i, (key, repo) in enumerate(REPOS.items(), start=1):
        if cancel is not None and cancel.is_set():
            emit("log", "已取消导入。")
            return False
        target = repo_dir(root, repo)
        emit("stage", (f"导入 {REPO_LABELS[key]}", i / len(REPOS)))
        src = snapshots.get(repo)
        if src is None:
            ok_all = False
            emit("log", f"[跳过] {REPO_LABELS[key]} 不在任何缓存里")
            continue
        target.mkdir(parents=True, exist_ok=True)
        copied = 0
        for item in src.rglob("*"):
            if not item.is_file():
                continue
            dest = target / item.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)
            copied += 1
        emit("log", f"✓ {REPO_LABELS[key]} 已从 {src.parent.parent.name} 导入（{copied} 个文件）")
    if ok_all:
        emit("log", "四个模型已全部落到本地目录。")
    else:
        emit("log", "部分模型未能导入，可改用在线下载。")
    return ok_all


def clear(root: Path, emit) -> None:
    for key, repo in REPOS.items():
        d = repo_dir(root, repo)
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            emit("log", f"已删除 {REPO_LABELS[key]} 的本地文件")
