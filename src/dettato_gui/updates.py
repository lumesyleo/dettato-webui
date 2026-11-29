"""依赖版本检查：dettato 看 GitHub 提交，其余看包索引。

两个坑值得记下来：

1. **torch 不能拿 PyPI 比。** PyPI 上的 torch 是 CPU 版，版本号可能比 CUDA 索引里的
   还新（例如 PyPI 2.15.0+cpu vs cu130 的 2.14.1+cu130）。照 PyPI 提示"有新版"，
   用户一点就会把 CUDA 版换成 CPU 版，显卡白装。所以 CUDA 版的 torch 只和同一个
   CUDA flavor 的索引比。

2. **dettato 装在 GitHub 提交上，版本号不会变。** 它长期停在 2.0.0，`pip show`
   永远显示"已是最新"。真正的判据是 direct_url.json 里记的 commit_id 与远端
   HEAD 的差异。
"""

from __future__ import annotations

import concurrent.futures
import html
import importlib.metadata as md
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from packaging.utils import parse_sdist_filename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from .config import torch_index_url
from .constants import DEFAULT_PYPI_INDEX, DEFAULT_TORCH_BASE
from .env_check import _pkg_version, _python, _stream, index_versions, pkg_args
from .logging_setup import get

log = get("install")

DETTATO_REPO = "https://github.com/kobimusic/dettato"
DETTATO_SLUG = "kobimusic/dettato"

# 依赖清单：key 用 PyPI 上的规范名，label 只是界面显示
PY_PACKAGES: list[tuple[str, str]] = [
    ("huggingface-hub", "huggingface_hub"),
    ("numpy", "numpy"),
    ("soundfile", "soundfile"),
    ("safetensors", "safetensors"),
    ("soxr", "soxr"),
    ("pretty-midi", "pretty_midi"),
]

STATUS_OK = "current"
STATUS_NEW = "outdated"
STATUS_UNKNOWN = "unknown"
STATUS_MISSING = "missing"


@dataclass
class Update:
    key: str
    label: str
    installed: str | None
    latest: str | None
    status: str
    detail: str
    action: str | None = None
    action_label: str = ""
    kind: str = "pypi"

    @property
    def actionable(self) -> bool:
        return bool(self.action)


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _get(url: str, timeout: float = 12.0, accept: str | None = None) -> bytes:
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "dettato-studio/update-check")
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(4 * 1024 * 1024)


def index_versions_simple(index: str, name: str, timeout: float = 12.0) -> list[Version]:
    """从 PEP 503 索引页读某个包的所有版本。索引页的链接文字就是文件名。"""
    base = (index or DEFAULT_PYPI_INDEX).rstrip("/")
    url = f"{base}/{_norm(name)}/"
    html = _get(url, timeout).decode("utf-8", "replace")
    found: set[Version] = set()
    for text in re.findall(r">([^<>]{3,200})</a>", html):
        filename = text.strip().split("#", 1)[0].split("?", 1)[0]
        if not filename or not filename[0].isalnum():
            continue
        try:
            if filename.endswith((".whl", ".zip")):
                _, ver, _, _ = parse_wheel_filename(filename)
            elif filename.endswith((".tar.gz", ".tar.bz2", ".tgz")):
                _, ver = parse_sdist_filename(filename)
            else:
                continue
        except Exception:
            # 有的镜像会带签名文件或 .metadata，直接跳过
            continue
        found.add(ver)
    return sorted(found)


def _latest(versions: list[Version]) -> Version | None:
    stable = [v for v in versions if not v.is_prerelease]
    pool = stable or versions
    return max(pool) if pool else None


def _fmt(v: Version | str | None) -> str:
    return str(v) if v is not None else "—"


def check_pypi(index: str, name: str, label: str, timeout: float = 12.0) -> Update:
    installed_raw = _pkg_version(name)
    try:
        versions = index_versions_simple(index, name, timeout)
    except Exception as exc:  # noqa: BLE001
        log.warning("查询 %s 版本失败：%s", name, exc)
        return Update(name, label, installed_raw, None, STATUS_UNKNOWN,
                      f"查不到最新版本（{type(exc).__name__}）", None, "", "pypi")
    latest = _latest(versions)
    if not installed_raw:
        return Update(name, label, None, _fmt(latest), STATUS_MISSING,
                      "未安装", f"pip:{name}", "安装", "pypi")
    try:
        cur = Version(installed_raw)
    except InvalidVersion:
        return Update(name, label, installed_raw, _fmt(latest), STATUS_UNKNOWN,
                      "版本号无法比较", None, "", "pypi")
    if latest is None:
        return Update(name, label, installed_raw, None, STATUS_UNKNOWN, "索引里没有可用版本", None, "", "pypi")
    if latest > cur:
        return Update(name, label, installed_raw, str(latest), STATUS_NEW,
                      f"可更新 {installed_raw} → {latest}", f"pip:{name}:{latest}", "更新", "pypi")
    note = "已是最新" if latest == cur else "已是最新（本地版本更高）"
    return Update(name, label, installed_raw, str(latest), STATUS_OK, note, None, "", "pypi")


def check_torch(cfg: dict) -> Update:
    """torch 分两种：CUDA 版跟轮子源比，CPU 版才跟 PyPI 比。"""
    raw = _pkg_version("torch")
    if not raw:
        return Update("torch", "PyTorch", None, None, STATUS_MISSING, "未安装",
                      "install_torch_cpu", "安装", "torch")
    local = raw.split("+", 1)[1] if "+" in raw else ""
    base_cur = Version(raw.split("+", 1)[0])

    if local.startswith("cu"):
        flavor = local
        base = (cfg.get("torch_base") or DEFAULT_TORCH_BASE).rstrip("/")
        try:
            vers = index_versions(flavor, timeout=15, base=base)
        except Exception:  # noqa: BLE001
            vers = []
        if not vers:
            return Update("torch", "PyTorch", raw, None, STATUS_UNKNOWN,
                          f"{flavor} 索引不可达，暂时查不到新版本", None, "", "torch")
        latest = vers[-1]
        latest_base = latest.split("+", 1)[0]
        label = latest if "+" in latest else f"{latest_base}+{flavor}"
        try:
            newer = Version(latest_base) > base_cur
        except InvalidVersion:
            newer = False
        if newer:
            return Update("torch", "PyTorch", raw, label, STATUS_NEW,
                          f"轮子源有 {latest_base}+{flavor}（当前 {raw}）",
                          "install_torch_cuda", "换成新版", "torch")
        return Update("torch", "PyTorch", raw, label, STATUS_OK,
                      f"已是最新（{flavor} 索引最高 {latest_base}）", None, "", "torch")

    # CPU 版：跟 PyPI 比，但别把用户往 CPU 上带——有显卡就给 CUDA 入口
    index = cfg.get("py_index") or DEFAULT_PYPI_INDEX
    up = check_pypi(index, "torch", "PyTorch")
    has_gpu = bool(shutil.which("nvidia-smi"))
    if has_gpu:
        up.detail += " · 检测到 NVIDIA 显卡，可切 CUDA 版"
        up.action = "install_torch_cuda"
        up.action_label = "换成 CUDA 版"
    return up


def _github_head() -> tuple[str, str, str, str] | None:
    """返回 (commit, 日期, 提交标题, 来源)。三条通道依次尝试，谁通用谁。"""
    # 1) Atom 源：不限流、不需要 token，国内比 API 更容易通
    try:
        body = _get(f"https://github.com/{DETTATO_SLUG}/commits/main.atom", timeout=10,
                    accept="application/atom+xml").decode("utf-8", "replace")
        m = re.search(r"Grit::Commit/([0-9a-f]{40})", body)
        if m:
            # 取第一个 <entry> 里的标题与时间，别拿到 feed 自己的标题
            entry = body.split("<entry>", 1)[1] if "<entry>" in body else body
            date = ""
            dm = re.search(r"<updated>([^<]+)</updated>", entry)
            if dm:
                date = dm.group(1)
            title = ""
            tm = re.search(r"<title[^>]*>\s*(.+?)\s*</title>", entry, re.S)
            if tm:
                title = html.unescape(re.sub(r"<[^>]+>", "", tm.group(1))).strip()
            return m.group(1), date, title, "atom"
    except Exception as exc:  # noqa: BLE001
        log.debug("Atom 查询失败：%s", exc)
    # 2) REST API
    try:
        body = _get(f"https://api.github.com/repos/{DETTATO_SLUG}/commits?per_page=1", timeout=10)
        data = json.loads(body)
        item = data[0]
        return (item["sha"], item.get("commit", {}).get("committer", {}).get("date", ""),
                (item.get("commit", {}).get("message") or "").splitlines()[0], "api")
    except Exception as exc:  # noqa: BLE001
        log.debug("GitHub API 查询失败：%s", exc)
    # 3) 本机 git（有装就能用，但可能也过不去）
    git = shutil.which("git")
    if git:
        try:
            out = subprocess.run([git, "ls-remote", DETTATO_REPO, "HEAD"],
                                 capture_output=True, text=True, timeout=15,
                                 creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.split()[0], "", "", "git"
        except Exception as exc:  # noqa: BLE001
            log.debug("git ls-remote 失败：%s", exc)
    return None


def installed_commit() -> str | None:
    try:
        dist = md.distribution("dettato")
        raw = dist.read_text("direct_url.json")
        if not raw:
            return None
        info = json.loads(raw)
        vcs = info.get("vcs_info") or {}
        return vcs.get("commit_id")
    except Exception:
        return None


def check_dettato(timeout: float = 15.0) -> Update:
    raw = _pkg_version("dettato")
    if not raw:
        return Update("dettato", "dettato（转写内核）", None, None, STATUS_MISSING,
                      "未安装，无法转写", "install_dettato", "安装", "git")
    cur = installed_commit()
    head = _github_head()
    short = (cur or "")[:7] or "未知"
    if head is None:
        return Update("dettato", "dettato（转写内核）", raw, None, STATUS_UNKNOWN,
                      f"本地 v{raw} · 提交 {short} · 暂时连不上 GitHub", None, "", "git")
    sha, date, title, source = head
    if cur and sha.startswith(cur[:7]):
        return Update("dettato", "dettato（转写内核）", raw, f"{sha[:7]}",
                      STATUS_OK, f"已是最新（提交 {sha[:7]}）", None, "", "git")
    when = date[:10] if date else ""
    detail = f"有新提交 {sha[:7]}" + (f"（{when}）" if when else "")
    if title:
        detail += f" · {title[:36]}"
    if not cur:
        detail = f"有新提交 {sha[:7]}（本地不是从 GitHub 装的）"
    return Update("dettato", "dettato（转写内核）", raw, f"{sha[:7]}", STATUS_NEW,
                  detail, "dettato", "更新", "git")


_LAST: dict | None = None


def last_result() -> dict | None:
    return _LAST


def check_all(cfg: dict, emit=None) -> list[Update]:
    """并发查所有依赖，结果缓存在模块里，页面刷新后还能直接渲染。"""
    global _LAST
    index = (cfg.get("py_index") or DEFAULT_PYPI_INDEX).rstrip("/")
    if emit:
        emit("log", f"检查依赖更新 · 包索引 {index}")

    items: list[Update] = []
    jobs = [(name, label) for name, label in PY_PACKAGES]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(check_pypi, index, name, label): (name, label) for name, label in jobs}
        futures[pool.submit(check_dettato)] = ("dettato", "")
        futures[pool.submit(check_torch, cfg)] = ("torch", "")
        for fut in concurrent.futures.as_completed(futures):
            name = futures[fut][0]
            try:
                up = fut.result()
            except Exception as exc:  # noqa: BLE001
                log.warning("检查 %s 失败：%s", name, exc)
                up = Update(name, name, _pkg_version(name), None, STATUS_UNKNOWN,
                            f"检查失败：{type(exc).__name__}")
            items.append(up)

    # 固定顺序：dettato 在最前，torch 次之，其余按名字
    order = {k: i for i, k in enumerate(["dettato", "torch"] + [n for n, _ in PY_PACKAGES])}
    items.sort(key=lambda u: order.get(u.key, 99))
    _LAST = {"checked": time.time(), "index": index, "items": items}
    if emit:
        news = [u for u in items if u.status == STATUS_NEW]
        emit("log", f"检查完成：{len(news)} 项可更新 / 共 {len(items)} 项")
        for u in news:
            emit("log", f"  · {u.label}  {u.detail}")
        emit("progress", {"overall": 1.0, "overall_text": "检查完成",
                          "current": 1.0, "current_text": f"{len(news)} 项可更新"})
    return items


# ---------------------------------------------------------------- 执行更新
def _dettato_cmd(cfg: dict, py: str, uv: str | None) -> list[str]:
    flags = pkg_args(cfg, uv)
    spec = f"dettato @ git+{DETTATO_REPO}"
    if uv:
        return [uv, "pip", "install", "--python", py, *flags, "--reinstall-package", "dettato", spec]
    return [py, "-m", "pip", "install", *flags, "--force-reinstall", "--no-deps", spec]


def install(items: list[Update], cfg: dict, emit, cancel=None) -> bool:
    """逐项更新。装完不重启也不会变——界面会提示重启。"""
    py = _python()
    uv = shutil.which("uv")
    total = max(1, len(items))
    ok_all = True
    for i, up in enumerate(items, start=1):
        if cancel is not None and cancel.is_set():
            emit("log", "已取消更新。")
            return False
        emit("progress", {
            "overall": (i - 1) / total,
            "overall_text": f"更新依赖 {i}/{total} · {up.label}",
            "current": 0.0,
            "current_text": f"{up.label} · 准备中",
        })
        emit("log", f"──── 更新 {up.label}（当前 {up.installed or '未安装'}）────")
        if up.key == "dettato":
            cmd = _dettato_cmd(cfg, py, uv)
        elif up.key == "torch":
            # torch 走专门的 CUDA 安装流程（要挑 flavor、下载 2GB 轮子）
            from .env_check import install_torch

            good = install_torch(True, emit, cancel, py, uv, cfg)
            ok_all = ok_all and good
            continue
        else:
            flags = pkg_args(cfg, uv)
            spec = f"{up.key}=={up.latest}" if up.latest else up.key
            cmd = ([uv, "pip", "install", "--python", py, *flags, spec] if uv
                   else [py, "-m", "pip", "install", *flags, spec])
        code = _stream(cmd, emit, cancel)
        if code == 0:
            emit("log", f"✓ {up.label} 已更新到 {up.latest or '最新版本'}")
        else:
            ok_all = False
            emit("log", f"[失败] {up.label} 更新返回 {code}")
        emit("progress", {
            "overall": i / total,
            "overall_text": f"更新依赖 {i}/{total}",
            "current": 1.0,
            "current_text": f"{up.label} · {'完成' if code == 0 else '失败'}",
        })
    return ok_all
