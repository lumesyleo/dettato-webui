"""环境自检与一键补齐。

自检刻意不导入 torch（导入要 2 秒左右），只读包元数据 + 调 nvidia-smi，
因此打开页面时能立刻出结果。真正的 CUDA 可用性在加载模型时再兜底。
"""

from __future__ import annotations

import concurrent.futures
import importlib.metadata as md
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import downloads, weights
from .config import apply_pkg_env, output_dir, pkg_net, torch_index_url, weights_root
from .constants import (
    CUDA_INDEX_ORDER,
    DL_MIRRORS,
    CUDA_MIN_DRIVER,
    DEFAULT_PYPI_INDEX,
    DEFAULT_TORCH_BASE,
)
from .logging_setup import get
from .paths import human_size, venv_python, wheel_cache, workdir

log = get("install")

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    key: str
    label: str
    status: str
    detail: str
    action: str | None = None
    action_label: str = ""


def _pkg_version(name: str) -> str | None:
    try:
        return md.version(name)
    except Exception:
        return None


def _run_quick(cmd: list[str], timeout: float = 6.0) -> str | None:
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if out.returncode == 0:
            return (out.stdout or "").strip()
    except Exception:
        pass
    return None


def gpu_hardware() -> list[dict]:
    """通过 nvidia-smi 读取显卡信息，不依赖 torch。"""
    out = _run_quick(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"])
    if not out:
        return []
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            gpus.append({"name": parts[0], "memory": f"{parts[1]} MiB", "driver": parts[2]})
    return gpus


def torch_build() -> tuple[str | None, str]:
    """返回 (版本, 'cuda'|'cpu')，仅从版本号后缀判断，不导入 torch。"""
    v = _pkg_version("torch")
    if not v:
        return None, "missing"
    return v, "cuda" if "+cu" in v else "cpu"


# ---------------------------------------------------------------- CUDA 安装
_WHEEL_RE = re.compile(r"torch-([^-]+)-cp(\d)(\d+)-cp\2\3-([A-Za-z0-9_]+)\.whl")


def _platform_tag() -> str:
    if os.name == "nt":
        return "win_amd64"
    if sys.platform.startswith("linux"):
        return "manylinux"
    return "macosx"


def _vkey(ver: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", ver.split("+")[0]))


def index_versions(flavor: str, timeout: float = 20.0, base: str | None = None) -> list[str]:
    """读轮子索引里**适配本机 Python/平台**的 torch 版本，升序返回。不导入 torch。"""
    root = (base or DEFAULT_TORCH_BASE).rstrip("/")
    if not flavor:
        return []
    url = f"{root}/{flavor}/torch/"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception:
        return []
    html = html.replace("%2B", "+")
    py = f"{sys.version_info.major}{sys.version_info.minor}"
    plat = _platform_tag()
    found = {
        m.group(1)
        for m in _WHEEL_RE.finditer(html)
        if m.group(2) + m.group(3) == py and plat in m.group(4)
    }
    return sorted(found, key=_vkey)


def _driver_major(gpus: list[dict]) -> int | None:
    for g in gpus:
        m = re.match(r"(\d+)", g.get("driver") or "")
        if m:
            return int(m.group(1))
    return None


# 索引页的 href 常常带 #sha256=... 片段，必须在 # 处截断，否则 278 个链接会漏掉 265 个
_HREF_RE = re.compile(r'href="([^"#]+\.whl)')


def find_wheel(flavor: str, ver: str, base: str | None = None, timeout: float = 20.0) -> tuple[str, str] | None:
    """在轮子索引里找到适配本机 Python/平台的**那个** whl，返回 (下载地址, 文件名)。

    拿到确切文件名是为了自己下载：uv 在管道里不出进度条，2 GB 的 torch 轮子
    「卡住不动」比慢更难受；自己下还能断点续传。
    """
    root = (base or DEFAULT_TORCH_BASE).rstrip("/")
    page = f"{root}/{flavor}/torch/"
    try:
        with urllib.request.urlopen(page, timeout=timeout) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        log.warning("读取轮子索引失败 %s：%s", page, exc)
        return None
    html = html.replace("%2B", "+")
    py = f"{sys.version_info.major}{sys.version_info.minor}"
    plat = _platform_tag()
    for m in _HREF_RE.finditer(html):
        href = m.group(1)
        name = href.rsplit("/", 1)[-1]
        if not name.startswith("torch-"):
            continue
        parts = name[: -len(".whl")].split("-")
        if len(parts) < 4:
            continue
        ver_tag, py_tag, plat_tag = parts[1], parts[2], "-".join(parts[3:])
        # cp314 与 cp314t（自由线程构建）不通用，必须精确相等
        if ver_tag.split("+")[0] != ver.split("+")[0] or py_tag != f"cp{py}" or plat not in plat_tag:
            continue
        url = urllib.parse.urljoin(page, href)
        log.info("匹配到轮子：%s", name)
        return url, name
    log.warning("索引里没有匹配 %s / Python %s / %s 的 %s 轮子", flavor, py, plat, ver)
    return None


def _faster_mirror(name: str, flavor: str, size: int | None, timeout: float = 6.0) -> str | None:
    """给已经解析出来的轮子文件名找一个更快的直链镜像。

    阿里云/清华的 pytorch-wheels 不是 pip 索引（没有 /torch/ 列表页），
    但它们原样镜像了同样的文件——解析仍走上交/官方，下载可以借它们提速。
    只认 Content-Length 与索引一致的，避免换了个文件还以为在断点续传。
    """
    if not size:
        return None
    quoted = urllib.parse.quote(name, safe="")
    candidates: list[tuple[float, str]] = []

    def head(base: str) -> tuple[float, str] | None:
        url = f"{base}/{flavor}/{quoted}"
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(_head_request(url), timeout=timeout) as resp:
                length = resp.headers.get("Content-Length")
                if length and length.isdigit() and int(length) == size:
                    return (time.perf_counter() - t0) * 1000, url
        except Exception:
            return None
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(DL_MIRRORS) or 1) as pool:
        for item in pool.map(head, DL_MIRRORS):
            if item:
                candidates.append(item)
    if not candidates:
        return None
    latency, url = min(candidates)
    log.info("直链镜像可用：%s（%.0fms，体积一致）", url.split("/")[2], latency)
    return url


def _head_request(url: str) -> urllib.request.Request:
    req = urllib.request.Request(url, method="HEAD")
    req.add_header("User-Agent", "dettato-studio/downloader")
    return req


def _download_wheel(url: str, name: str, emit, cancel, timeout: float, size: int | None = None,
                    flavor: str = "") -> Path | None:
    """把轮子下到 .cache/wheels/，带断点。返回本地路径。"""
    dest = wheel_cache() / name
    if size is None:
        size = downloads.probe_size(url, timeout=min(timeout, 20))
    if dest.exists() and (size is None or dest.stat().st_size == size):
        emit("log", f"轮子已在本地缓存：{dest.name}（{human_size(dest.stat().st_size)}）")
        return dest
    if downloads.partial_bytes():
        emit("log", f"发现 {human_size(downloads.partial_bytes())} 未下完的轮子分片，接着下。")
    mirror = _faster_mirror(name, flavor, size) if flavor else None
    if mirror:
        emit("log", "改用更快的直链镜像下载（与原文件同体积，可断点续传）。")
        url = mirror
    task = downloads.Task(url=url, dest=dest, label=name, size=size, repo="torch")
    emit("log", f"下载轮子 → {dest}")
    if size:
        emit("log", f"体积 {human_size(size)}；中断后重新点会从断点继续。")

    def report(p) -> None:
        emit("progress", {
            "overall": p.overall, "overall_text": p.overall_text or "下载 torch 轮子",
            "current": p.current, "current_text": p.current_text,
        })

    ok = downloads.fetch(
        task, report=report, cancel=cancel, timeout=timeout, retries=4,
        overall_total=size, title="下载 torch 轮子",
    )
    if not ok:
        emit("log", "[失败] 轮子没下完。断点已保留，重新点一次会接着下。")
        return None
    return dest


def pick_cuda_target(emit=lambda *_: None, base: str | None = None) -> tuple[str, str] | None:
    """在驱动支持的前提下，挑版本最新的 CUDA 源。返回 (flavor, version)。"""
    driver = _driver_major(gpu_hardware())
    py = f"{sys.version_info.major}.{sys.version_info.minor}"
    emit("log", f"查询可用 CUDA 轮子（Python {py}，驱动主版本 {driver if driver else '未知'}）…")
    for flavor in CUDA_INDEX_ORDER:
        need = CUDA_MIN_DRIVER.get(flavor, 0)
        if driver is not None and driver < need:
            emit("log", f"  {flavor}：需要驱动 ≥ {need}，本机 {driver}，跳过")
            continue
        vers = index_versions(flavor, base=base)
        if not vers:
            emit("log", f"  {flavor}：索引不可达，或没有匹配当前 Python 的轮子")
            continue
        emit("log", f"  {flavor}：最新 {vers[-1]}")
        return flavor, vers[-1]
    return None


def probe_torch(py: str, timeout: float = 180.0) -> dict | None:
    """用目标解释器真实导入 torch，返回版本信息。装完必做这一步验证。"""
    script = (
        "import torch;"
        "print('__ver__', torch.__version__);"
        "print('__cuda_build__', torch.version.cuda);"
        "print('__cuda_ok__', torch.cuda.is_available());"
        "print('__name__', torch.cuda.get_device_name(0) if torch.cuda.is_available() else '-')"
    )
    out = _run_quick([py, "-c", script], timeout=timeout)
    if not out:
        return None
    info: dict = {}
    for line in out.splitlines():
        if line.startswith("__"):
            k, _, v = line.partition(" ")
            info[k.strip("_")] = v.strip()
    return info or None


def install_torch(cuda: bool, emit, cancel=None, py: str | None = None, uv: str | None = None,
                  cfg: dict | None = None) -> bool:
    """安装/替换 PyTorch。

    关键点：轮子索引里的版本通常**低于** PyPI（例如 PyPI 2.15.0+cpu vs cu128 的 2.11.0），
    所以必须显式钉版本；用 `--upgrade torch` 会被判定为"已是最新"而静默空转。
    """
    cfg = cfg or {}
    py = py or _python()
    uv = uv if uv is not None else shutil.which("uv")
    base = (cfg.get("torch_base") or DEFAULT_TORCH_BASE).strip().rstrip("/")

    if "torch" in sys.modules:
        emit("log", "[注意] 当前进程已加载 torch，Windows 会锁住 dll，替换可能失败。")
        emit("log", "       若失败，请先关闭本程序，再运行：python -m dettato_gui --install-cuda")

    if cuda:
        target = pick_cuda_target(emit, base)
        if target is None:
            emit("log", "[失败] 没有找到可用的 CUDA 轮子。可在设置里换个轮子源，或继续用 CPU 版。")
            return False
        flavor, ver = target
        idx = torch_index_url(cfg, flavor)
        emit("log", f"计划安装 torch {ver}（{flavor}）")
    else:
        vers = index_versions("cpu", base=base)
        flavor, ver = "cpu", (vers[-1] if vers else None)
        idx = torch_index_url(cfg, "cpu")
        emit("log", f"计划安装 torch {ver or '最新版'}（cpu）")

    cur = _pkg_version("torch")
    wheel: Path | None = None
    if cur:
        emit("log", f"当前版本：{cur}")
    if ver and cur == ver:
        emit("log", f"版本已经一致（{cur}），跳过下载。轮子源：{idx}")
    else:
        if ver and cur and _vkey(ver) < _vkey(cur):
            emit("log", f"[说明] {ver} 比本机的 {cur} 低一个小版本——这是该轮子源的上限，")
            emit("log", "       dettato 只要求 torch>=2.2，可以正常用；想回退随时点回去。")
        spec = f"torch=={ver}" if ver else "torch"
        emit("progress", {"overall": 0.0, "overall_text": f"安装 PyTorch {ver or ''}".strip(),
                          "current": 0.0, "current_text": "查找轮子…"})
        emit("log", f"轮子源：{idx}")

        # 先自己把轮子下下来：能显示字节进度，断点续传，还能避开 uv 在管道里不出进度条
        wheel = None
        if ver:
            found = find_wheel(flavor, ver, base)
            if found:
                url, name = found
                emit("log", f"轮子：{name}")
                wheel = _download_wheel(url, name, emit, cancel, timeout=60.0, flavor=flavor)
            else:
                emit("log", "索引里没匹配到本机可用的轮子，改由 uv 直接解析。")

        if wheel is not None:
            emit("progress", {"overall": 0.9, "overall_text": "安装 PyTorch",
                              "current": 0.9, "current_text": "uv 正在安装本地轮子…"})
            flags = pkg_args(cfg, uv)
            # --reinstall-package：上一次装到一半（或 DLL 缺失）时，同名版本会被跳过，
            # 结果留下一个 import 不了的 torch。显式重装最省事。
            cmd = ([uv, "pip", "install", "--python", py, *flags, "--reinstall-package", "torch", str(wheel)]
                   if uv
                   else [py, "-m", "pip", "install", *flags, "--force-reinstall", "--no-deps", str(wheel)])
            code = _stream(cmd, emit, cancel)
            if code != 0:
                emit("log", f"[警告] 用本地轮子安装返回 {code}，改走索引再试一次。")
                wheel = None

        if wheel is None:
            emit("progress", {"overall": 0.3, "overall_text": f"安装 PyTorch {ver or ''}".strip(),
                              "current": 0.3, "current_text": "由 uv 解析并下载（无进度显示）"})
            emit("log", "体积约 2~3 GB，视网速可能要几分钟到几十分钟，期间日志会持续输出。")
            flags = pkg_args(cfg, uv, index=idx)
            cmd = ([uv, "pip", "install", "--python", py, *flags, spec]
                   if uv else [py, "-m", "pip", "install", *flags, spec])
            code = _stream(cmd, emit, cancel)
            if code != 0:
                emit("log", f"[失败] 安装返回 {code}。常见原因：磁盘/网络中断，或 torch 正被占用（先关程序再装）。")
                return False

    # 装完必须真导入一次验证，别只看退出码
    emit("progress", {"overall": 0.95, "overall_text": "验证 PyTorch",
                      "current": 0.95, "current_text": "真实导入一次…"})
    info = probe_torch(py)
    if info is None and wheel is not None and uv:
        # uv 的缓存里可能留着上一次装到一半的旧文件（硬链接被复用），
        # 表现是 import 时报某个 dll 找不到。绕过缓存重解一次包，代价几十秒。
        emit("log", "[重试] 导入失败，可能是 uv 缓存里的旧文件不完整，绕过缓存重装一次…")
        retry = [uv, "pip", "install", "--python", py, *pkg_args(cfg, uv),
                 "--reinstall", "--no-cache", str(wheel)]
        if _stream(retry, emit, cancel) == 0:
            info = probe_torch(py)
    if info is None:
        emit("log", "[失败] 无法用该解释器导入 torch，安装可能没落到本环境。")
        return False
    emit("log", f"验证：torch {info.get('ver')} · CUDA 构建 {info.get('cuda_build')} · 可用 {info.get('cuda_ok')}")
    if cuda and str(info.get("cuda_ok")).lower() != "true":
        emit("log", "[警告] torch 已是 CUDA 构建但显卡不可用：多为驱动版本过低，去 NVIDIA 官网更新驱动后重试。")
        return False
    if cuda:
        emit("log", f"✓ GPU 已就绪：{info.get('name')}")
    emit("progress", {"overall": 1.0, "overall_text": "PyTorch 安装完成",
                      "current": 1.0, "current_text": f"torch {info.get('ver')}"})
    emit("log", "✓ 完成。请**关闭本程序后重新启动**，面板才会切到新版本。")
    return True



def collect(cfg: dict) -> list[Check]:
    checks: list[Check] = []

    checks.append(Check(
        "python", "Python 解释器", OK,
        f"{platform.python_version()} · {sys.prefix}",
    ))

    uv = shutil.which("uv")
    checks.append(Check(
        "uv", "uv 包管理器",
        OK if uv else WARN,
        uv or "未找到 uv，将退回 pip",
        None if uv else "install_uv", "" if uv else "安装说明",
    ))

    ff = shutil.which("ffmpeg")
    fp = shutil.which("ffprobe")
    if ff and fp:
        ver = (_run_quick(["ffmpeg", "-version"]) or "").splitlines()
        checks.append(Check("ffmpeg", "FFmpeg", OK, ver[0][:60] if ver else "已安装"))
    else:
        checks.append(Check(
            "ffmpeg", "FFmpeg", WARN,
            "缺失：mp3/m4a 等格式将无法解码（wav/flac 仍可用）",
            "ffmpeg_hint", "安装方法",
        ))

    tv, build = torch_build()
    gpus = gpu_hardware()
    if tv is None:
        checks.append(Check("torch", "PyTorch", FAIL, "未安装", "install_torch_cuda" if gpus else "install_torch_cpu", "安装"))
    elif gpus and build == "cpu":
        checks.append(Check(
            "torch", "PyTorch", WARN,
            f"{tv}（CPU 版，未启用显卡）",
            "install_torch_cuda", "换成 CUDA 版",
        ))
    elif gpus:
        checks.append(Check("torch", "PyTorch", OK, f"{tv}（CUDA 版）"))
    else:
        checks.append(Check("torch", "PyTorch", OK, f"{tv}（CPU 版，未检测到 NVIDIA 显卡）"))

    if gpus:
        detail = "；".join(f"{g['name']} · {g['memory']}" for g in gpus[:2])
        checks.append(Check("gpu", "显卡", OK, detail))
    else:
        checks.append(Check("gpu", "显卡", WARN, "未检测到 NVIDIA 显卡，将使用 CPU"))

    dv = _pkg_version("dettato")
    checks.append(Check(
        "dettato", "dettato 库",
        OK if dv else FAIL,
        f"v{dv}" if dv else "未安装，无法转写",
        None if dv else "install_dettato", "" if dv else "安装",
    ))

    root = weights_root(cfg)
    sts = weights.scan(root)
    ready = [s for s in sts if s.ok]
    total = sum(s.size for s in sts)
    if len(ready) == len(sts):
        checks.append(Check("weights", "模型权重", OK, f"4/4 就绪 · {human_size(total)} · {root}"))
    else:
        miss = "、".join(s.label for s in sts if not s.ok)
        checks.append(Check(
            "weights", "模型权重", FAIL if not ready else WARN,
            f"缺少 {miss} · 目标目录 {root}",
            "download_weights", "下载权重",
        ))

    try:
        out = output_dir(cfg)
        out.mkdir(parents=True, exist_ok=True)
        probe = out / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        checks.append(Check("output", "输出目录", OK, str(out)))
    except Exception as exc:  # noqa: BLE001
        checks.append(Check("output", "输出目录", FAIL, f"不可写：{exc}"))

    try:
        usage = shutil.disk_usage(workdir())
        free = usage.free / (1024 ** 3)
        checks.append(Check(
            "disk", "磁盘空间", OK if free > 5 else WARN,
            f"{workdir().drive} 剩余 {free:.1f} GB",
        ))
    except Exception:
        pass

    return checks


# ---------------------------------------------------------------- 包源
_UV_INDEX_FLAG: list[str] | None = None


def _uv_index_flag(uv: str) -> list[str]:
    """uv 0.5+ 用 --default-index，老版本只有 --index-url。只探测一次。"""
    global _UV_INDEX_FLAG
    if _UV_INDEX_FLAG is None:
        flag = ["--index-url"]
        out = _run_quick([uv, "pip", "install", "--help"], timeout=20) or ""
        if "--default-index" in out:
            flag = ["--default-index"]
        _UV_INDEX_FLAG = flag
        log.debug("uv 索引参数：%s", flag[0])
    return _UV_INDEX_FLAG


def pkg_args(cfg: dict, uv: str | None, index: str | None = None) -> list[str]:
    """拼 pip / uv 的索引与网络参数。index 为空时用配置里的包源。"""
    url = (index or cfg.get("py_index") or DEFAULT_PYPI_INDEX).strip().rstrip("/")
    timeout, retries = pkg_net(cfg)
    parts = urlsplit(url)
    insecure = parts.scheme == "http" and bool(parts.hostname)
    if uv:
        args = [*_uv_index_flag(uv), url]
        if insecure:
            args += ["--allow-insecure-host", parts.hostname or ""]
        return args
    args = ["--index-url", url, "--timeout", str(timeout), "--retries", str(retries)]
    if insecure:
        args += ["--trusted-host", parts.hostname or ""]
    return args


def probe_index(url: str | None, timeout: float = 8.0) -> dict:
    """探测包索引是否可用、延迟多少。返回 {ok, latency, detail}。

    取 /pip/ 的 simple 页面——PEP 503 要求必须存在，且体积只有几十 KB。
    """
    base = (url or DEFAULT_PYPI_INDEX).strip().rstrip("/")
    target = f"{base}/pip/"
    log.info("探测包索引：%s", base)
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(target, method="GET")
        req.add_header("User-Agent", "dettato-studio/probe")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(4096).decode("utf-8", "replace").lower()
            elapsed = (time.perf_counter() - t0) * 1000
            if resp.status >= 400:
                return {"ok": False, "latency": None, "detail": f"HTTP {resp.status}"}
            # 正常的 simple 页面一定包含 pip 的若干 wheel 链接
            if "pip-" not in body and "<a " not in body:
                return {"ok": False, "latency": elapsed, "detail": "返回内容不像 simple 索引"}
            log.info("包索引可用：%s · %.0fms", base, elapsed)
            return {"ok": True, "latency": elapsed, "detail": target}
    except urllib.error.HTTPError as exc:
        detail = "HTTP 404（索引路径不对，正常应是 …/simple）" if exc.code == 404 else f"HTTP {exc.code}"
        log.warning("包索引不可用：%s（%s）", base, detail)
        return {"ok": False, "latency": None, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        log.warning("包索引不可用：%s（%s）", base, exc)
        return {"ok": False, "latency": None, "detail": f"{type(exc).__name__}：{exc}"}


def probe_torch_base(base: str | None, flavor: str = "cu130", timeout: float = 8.0) -> dict:
    """探测 PyTorch 轮子源是否可用。返回 {ok, latency, detail, has_torch}。

    取 <基址>/<flavor>/torch/ 页面——多花几 KB，但能同时确认"索引可达"和"这里真有 torch"，
    避免用户对着一个 200 首页的空目录反复试。
    """
    root = (base or DEFAULT_TORCH_BASE).strip().rstrip("/")
    target = f"{root}/{flavor}/torch/"
    log.info("探测轮子源：%s", target)
    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(target, method="GET")
        req.add_header("User-Agent", "dettato-studio/probe")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(8192).decode("utf-8", "replace").lower()
            elapsed = (time.perf_counter() - t0) * 1000
            has_torch = "torch-" in body or "<a " in body
            if not has_torch:
                return {"ok": False, "latency": elapsed, "detail": "页面里没有 torch 轮子", "has_torch": False}
            log.info("轮子源可用：%s · %.0fms", target, elapsed)
            return {"ok": True, "latency": elapsed, "detail": target, "has_torch": True}
    except urllib.error.HTTPError as exc:
        detail = f"HTTP {exc.code}（这个源没有 /{flavor}/ 目录，换个源或等它同步）" \
            if exc.code == 404 else f"HTTP {exc.code}"
        log.warning("轮子源不可用：%s（%s）", target, detail)
        return {"ok": False, "latency": None, "detail": detail, "has_torch": False}
    except Exception as exc:  # noqa: BLE001
        log.warning("轮子源不可用：%s（%s）", target, exc)
        return {"ok": False, "latency": None, "detail": f"{type(exc).__name__}：{exc}", "has_torch": False}


def _python() -> str:
    p = venv_python()
    return str(p) if p else sys.executable


# 正在跑的外部进程（pip / uv 等），强制停止时直接掐掉
_ACTIVE_PROCS: set = set()
_ACTIVE_LOCK = threading.Lock()


def kill_active() -> int:
    """终止所有由本程序拉起的子进程，返回终止数量。"""
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE_PROCS)
    killed = 0
    for proc in procs:
        try:
            if proc.poll() is not None:
                continue
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            killed += 1
            log.warning("已终止子进程 pid=%s", proc.pid)
        except Exception:  # noqa: BLE001
            log.exception("终止子进程失败：%s", getattr(proc, "pid", "?"))
    return killed


def _stream(cmd: list[str], emit, cancel=None, cwd: Path | None = None) -> int:
    emit("log", "$ " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1, cwd=str(cwd or workdir()), env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError:
        emit("log", f"[失败] 找不到命令：{cmd[0]}")
        return 127
    with _ACTIVE_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                proc.terminate()
                emit("log", "已取消。")
                break
            text = line.rstrip()
            if text:
                emit("log", text)
        proc.wait()
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_PROCS.discard(proc)
    return proc.returncode


def apply_fix(action: str, cfg: dict, emit, cancel=None) -> bool:
    """执行一项补齐动作，返回是否成功。"""
    py = _python()
    uv = shutil.which("uv")
    apply_pkg_env(cfg)   # 刚在界面里改过包源时，子进程也要立刻用新的

    if action == "install_deps":
        emit("stage", ("安装 Python 依赖", 0.1))
        emit("log", f"包源：{cfg.get('py_index') or DEFAULT_PYPI_INDEX}")
        flags = pkg_args(cfg, uv)
        if uv:
            code = _stream([uv, "pip", "install", "--python", py, *flags, "-e", "."], emit, cancel)
        else:
            code = _stream([py, "-m", "pip", "install", *flags, "-e", "."], emit, cancel)
        emit("log", "依赖安装完成。" if code == 0 else f"依赖安装失败（退出码 {code}）。")
        return code == 0

    if action == "install_dettato":
        emit("stage", ("安装 dettato（来自 GitHub）", 0.1))
        flags = pkg_args(cfg, uv)
        cmd = ([uv, "pip", "install", "--python", py, *flags, "dettato @ git+https://github.com/kobimusic/dettato"]
               if uv else [py, "-m", "pip", "install", *flags, "dettato @ git+https://github.com/kobimusic/dettato"])
        code = _stream(cmd, emit, cancel)
        emit("log", "dettato 安装完成。" if code == 0 else f"安装失败（退出码 {code}），请检查网络。")
        return code == 0

    if action in ("install_torch_cuda", "install_torch_cpu"):
        return install_torch(action == "install_torch_cuda", emit, cancel, py, uv, cfg)

    if action == "download_weights":
        emit("stage", ("准备下载权重", 0.0))
        try:
            retries = max(1, int(cfg.get("hf_retries") or 3))
        except (TypeError, ValueError):
            retries = 3
        try:
            timeout = max(5, int(cfg.get("hf_timeout") or 30))
        except (TypeError, ValueError):
            timeout = 30
        emit("log", f"下载源：{cfg.get('hf_endpoint') or '官方'} · 重试 {retries} 次 · 超时 {timeout}s")
        return weights.download(
            weights_root(cfg), cfg.get("hf_endpoint"), emit, cancel,
            retries=retries, timeout=timeout,
        )

    if action == "import_weights":
        return weights.import_from_cache(weights_root(cfg), cfg.get("hf_endpoint"), emit, cancel)

    if action == "install_uv":
        emit("log", "Windows 可用 PowerShell 安装 uv：")
        emit("log", '  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"')
        emit("log", "或直接运行项目里的 scripts/init.ps1。")
        return True

    if action == "ffmpeg_hint":
        emit("log", "Windows 安装 FFmpeg 的两种方式：")
        emit("log", "  1) winget install Gyan.FFmpeg")
        emit("log", "  2) 到 https://www.gyan.dev/ffmpeg/builds/ 下载，解压后把 bin 目录加入 PATH")
        emit("log", "装完重启本程序即可。缺失时 wav/flac 仍可正常转写。")
        return True

    emit("log", f"未知操作：{action}")
    return False
