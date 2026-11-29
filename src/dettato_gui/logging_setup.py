"""终端日志：统一格式、同时写文件，方便排查。

约定：
- 控制台只输出本项目关键事件（INFO），`-v` 打开 DEBUG，并把 uvicorn 访问日志放出来；
- 文件始终记录 DEBUG 级别，落在 `logs/studio-YYYYMMDD.log`，出问题让它发这个文件即可。
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

from .paths import workdir

FORMAT = "%(asctime)s %(levelname)-7s %(name)-18s %(message)s"
DATEFMT = "%H:%M:%S"

# 这些库在 DEBUG 下会刷屏，单独压住
NOISY = ("urllib3", "httpx", "httpcore", "asyncio", "multipart", "python_multipart",
         "engineio", "socketio", "nicegui.client", "watchfiles")


def setup(verbose: bool = False, log_file: bool = True) -> Path | None:
    """配置根日志。返回日志文件路径（未启用时 None）。可重复调用。"""
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.DEBUG)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter(FORMAT, DATEFMT))
    root.addHandler(console)

    path: Path | None = None
    if log_file:
        try:
            folder = workdir() / "logs"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"studio-{datetime.now():%Y%m%d}.log"
            fh = logging.FileHandler(path, encoding="utf-8")
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(logging.Formatter(FORMAT, DATEFMT))
            root.addHandler(fh)
        except Exception:  # noqa: BLE001 - 日志写不了也不能拖垮启动
            path = None

    for name in NOISY:
        logging.getLogger(name).setLevel(logging.WARNING if not verbose else logging.INFO)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO if verbose else logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO if verbose else logging.WARNING)
    return path


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"dettato.{name}")


log = get("app")
