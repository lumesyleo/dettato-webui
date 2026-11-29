"""路径解析：工作目录、输入/输出/权重目录。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .constants import AUDIO_EXTS


def workdir() -> Path:
    """项目工作目录：优先环境变量，其次向上查找 pyproject.toml，最后退回当前目录。"""
    env = os.environ.get("DETTATO_STUDIO_HOME")
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    return Path.cwd().resolve()


def ensure_dir(path: str | Path) -> Path:
    p = Path(path).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


def state_dir() -> Path:
    """运行状态目录：任务快照、断点临时文件都放这里，和 output/ 分开。"""
    return ensure_dir(workdir() / ".state")


def wheel_cache() -> Path:
    """下载好的轮子缓存。断点续传的 .part 也留在这里，下次接着下。"""
    return ensure_dir(workdir() / ".cache" / "wheels")


def download_tmp() -> Path:
    """权重下载的半成品目录（.part）。独立出来便于一眼看出没下完的东西。"""
    return ensure_dir(workdir() / ".cache" / "partial")


def venv_python() -> Path | None:
    """当前解释器所在 venv 的 python.exe（用于调用 uv pip install）。"""
    for candidate in (Path(sys.executable),):
        if candidate.exists():
            return candidate
    return None


def find_audio(root: str | Path) -> list[Path]:
    """递归收集音频文件，按路径排序。"""
    base = Path(root).expanduser()
    if base.is_file():
        return [base] if base.suffix.lower() in AUDIO_EXTS else []
    out: list[Path] = []
    for p in sorted(base.rglob("*")):
        if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
            out.append(p)
    return out


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit in ("B", "KB") else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def human_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    m, s = divmod(int(round(seconds)), 60)
    if m < 60:
        return f"{m} 分 {s:02d} 秒"
    h, m = divmod(m, 60)
    return f"{h} 小时 {m:02d} 分"
