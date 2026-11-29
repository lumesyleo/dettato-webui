"""运行配置：持久化到工作目录下的 app_settings.json，并在启动时注入环境变量。

接管 Hugging Face 下载位置的关键有三点：
  1. HF_HOME / HF_HUB_CACHE 指向权重目录，任何漏网的 hf_hub_download 也落在工作目录里；
  2. 权重齐全时设置 DETTATO_WEIGHTS，dettato 直接读本地文件，完全不走网络；
  3. 镜像地址写入 HF_ENDPOINT，并在 huggingface_hub 已导入时同步常量。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .constants import (
    DEFAULT_ENDPOINT,
    DEFAULT_PYPI_INDEX,
    DEFAULT_TORCH_BASE,
    MODEL_FILES,
    NET_DEFAULTS,
    PKG_DEFAULTS,
    REPOS,
    TORCH_FLAVORS,
)
from .paths import ensure_dir, workdir

CONFIG_NAME = "app_settings.json"

DEFAULTS: dict = {
    "weights_dir": "",      # 空 => <工作目录>/models
    "output_dir": "",       # 空 => <工作目录>/output
    "input_dir": "",        # 空 => <工作目录>/input
    "device": "auto",
    "hf_endpoint": DEFAULT_ENDPOINT,
    "hf_timeout": NET_DEFAULTS["hf_timeout"],   # 单个请求的超时（秒）
    "hf_retries": NET_DEFAULTS["hf_retries"],   # 每个文件的重试次数
    "py_index": DEFAULT_PYPI_INDEX,             # pip / uv 的包索引
    "py_timeout": PKG_DEFAULTS["py_timeout"],
    "py_retries": PKG_DEFAULTS["py_retries"],
    "torch_base": DEFAULT_TORCH_BASE,           # PyTorch 轮子基址（后接 /cu128 等）
}


def _normalize_base(raw: str | None, forbid: tuple[str, ...] = ()) -> tuple[str | None, str]:
    """把用户填的地址规范成基址。返回 (地址, 错误说明)，二者必有一空。"""
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        return None, "地址不能为空"
    if " " in text or "\t" in text:
        return None, "地址里不能有空格"
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        return None, f"只支持 http/https，当前是 {parts.scheme or '空'}"
    if not parts.netloc:
        return None, "地址里缺少域名"
    path = parts.path.rstrip("/")
    for suffix in forbid:
        if path.endswith(suffix):
            return None, f"只填到域名（或反向代理前缀）即可，不要带 {suffix}"
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


def normalize_endpoint(raw: str | None) -> tuple[str | None, str]:
    """Hugging Face endpoint。"""
    return _normalize_base(raw, forbid=("/api", "/resolve"))


def normalize_index(raw: str | None) -> tuple[str | None, str]:
    """pip / uv 的包索引地址。

    只填域名或仓库前缀时补 /simple（PEP 503 的规范入口）：
        mirrors.ustc.edu.cn/pypi  →  https://mirrors.ustc.edu.cn/pypi/simple
    已经是 …/simple 的保持原样；devpi 的 …/+simple 也不会被改写。
    """
    url, err = _normalize_base(raw, forbid=("/packages",))
    if err:
        return None, err
    parts = urlsplit(url or "")
    path = parts.path
    if not path:
        path = "/simple"
    elif not (path.endswith("/simple") or path.endswith("+simple")):
        path = path + "/simple"
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


def normalize_torch_base(raw: str | None) -> tuple[str | None, str]:
    """PyTorch 轮子基址。允许把 /cu128 之类的 flavor 一起粘进来，这里帮它剥掉。"""
    url, err = _normalize_base(raw, forbid=("/torch",))
    if err:
        return None, err
    parts = urlsplit(url or "")
    segs = [s for s in parts.path.split("/") if s]
    if segs and segs[-1].lower() in TORCH_FLAVORS:
        segs.pop()
    path = "/" + "/".join(segs) if segs else ""
    return urlunsplit((parts.scheme, parts.netloc, path, "", "")), ""


def torch_index_url(cfg: dict, flavor: str) -> str:
    base = (cfg.get("torch_base") or DEFAULT_TORCH_BASE).strip().rstrip("/")
    return f"{base}/{flavor}"


def pkg_net(cfg: dict) -> tuple[int, int]:
    """(超时秒, 重试次数)，容错旧配置里的空值/字符串。"""
    try:
        timeout = max(5, int(cfg.get("py_timeout") or PKG_DEFAULTS["py_timeout"]))
    except (TypeError, ValueError):
        timeout = PKG_DEFAULTS["py_timeout"]
    try:
        retries = max(1, int(cfg.get("py_retries") or PKG_DEFAULTS["py_retries"]))
    except (TypeError, ValueError):
        retries = PKG_DEFAULTS["py_retries"]
    return timeout, retries


def config_path() -> Path:
    return workdir() / CONFIG_NAME


def load() -> dict:
    cfg = dict(DEFAULTS)
    path = config_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # 以 _on 结尾的是镜像开关，由组件按需绑定，无法在 DEFAULTS 里穷举；
                # 当成未知键丢掉的话，用户关掉镜像、重启又会被推断成「启用」。
                cfg.update({k: v for k, v in data.items()
                            if k in DEFAULTS or k.endswith("_on")})
        except Exception:
            pass
    return cfg


def save(cfg: dict) -> None:
    path = config_path()
    ensure_dir(path.parent)
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def weights_root(cfg: dict) -> Path:
    raw = (cfg.get("weights_dir") or "").strip()
    return Path(raw).expanduser().resolve() if raw else (workdir() / "models")


def output_dir(cfg: dict) -> Path:
    raw = (cfg.get("output_dir") or "").strip()
    return Path(raw).expanduser().resolve() if raw else (workdir() / "output")


def input_dir(cfg: dict) -> Path:
    raw = (cfg.get("input_dir") or "").strip()
    return Path(raw).expanduser().resolve() if raw else (workdir() / "input")


def repo_dir(root: Path, repo: str) -> Path:
    """本地权重子目录名，与 dettato/hub.py 的 DETTATO_WEIGHTS 约定一致。"""
    return root / repo.split("/", 1)[1]


def missing_repos(root: Path) -> list[str]:
    """返回不完整的仓库 key 列表。"""
    missing = []
    for key, repo in REPOS.items():
        d = repo_dir(root, repo)
        if not all((d / f).is_file() for f in MODEL_FILES):
            missing.append(key)
    return missing


def weights_ready(cfg: dict) -> bool:
    return not missing_repos(weights_root(cfg))


def apply_env(cfg: dict) -> None:
    """把配置写进进程环境变量。必须在导入 huggingface_hub 之前调用。"""
    root = ensure_dir(weights_root(cfg))
    os.environ["HF_HOME"] = str(root)
    os.environ["HF_HUB_CACHE"] = str(root / ".hf-cache")
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")

    endpoint = (cfg.get("hf_endpoint") or DEFAULT_ENDPOINT).strip()
    if endpoint and endpoint.rstrip("/") != DEFAULT_ENDPOINT:
        os.environ["HF_ENDPOINT"] = endpoint.rstrip("/")
        # Xet 存储后端不认镜像域名，走镜像时关掉，避免卡在 xet-bridge 上
        os.environ["HF_HUB_DISABLE_XET"] = "1"
    else:
        os.environ.pop("HF_ENDPOINT", None)
        os.environ.pop("HF_HUB_DISABLE_XET", None)

    # 弱网：放宽单请求超时，跨境链路默认的 10 秒经常不够
    try:
        timeout = max(5, int(cfg.get("hf_timeout") or NET_DEFAULTS["hf_timeout"]))
    except (TypeError, ValueError):
        timeout = NET_DEFAULTS["hf_timeout"]
    os.environ["HF_HUB_DOWNLOAD_TIMEOUT"] = str(timeout)
    os.environ["HF_HUB_ETAG_TIMEOUT"] = str(timeout)

    apply_pkg_env(cfg)

    if weights_ready(cfg):
        os.environ["DETTATO_WEIGHTS"] = str(root)
    else:
        os.environ.pop("DETTATO_WEIGHTS", None)

    sync_hf_constants()


# 启动时环境里已有的包源设置，用于判断"用户自己配过镜像"
_AMBIENT_PKG_ENV = {
    k: os.environ.get(k)
    for k in ("PIP_INDEX_URL", "UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_TRUSTED_HOST", "UV_INSECURE_HOST")
}


def apply_pkg_env(cfg: dict) -> None:
    """把包源与超时写进环境变量，pip / uv 子进程会继承。"""
    idx = (cfg.get("py_index") or DEFAULT_PYPI_INDEX).strip().rstrip("/")
    timeout, retries = pkg_net(cfg)

    # 配置还是"官方"、而 shell 里本来就配了镜像时，不覆盖用户的环境
    ambient = _AMBIENT_PKG_ENV.get("PIP_INDEX_URL") or _AMBIENT_PKG_ENV.get("UV_DEFAULT_INDEX")
    keep_ambient = idx == DEFAULT_PYPI_INDEX.rstrip("/") and bool(ambient)
    if not keep_ambient:
        os.environ["PIP_INDEX_URL"] = idx
        os.environ["UV_DEFAULT_INDEX"] = idx

    os.environ["PIP_DEFAULT_TIMEOUT"] = str(timeout)
    os.environ["PIP_RETRIES"] = str(retries)
    os.environ["UV_HTTP_TIMEOUT"] = str(timeout)
    os.environ["UV_HTTP_RETRIES"] = str(retries)

    # 自建的 http 源必须显式放行，否则 pip 以「不受信任」直接拒绝
    parts = urlsplit(os.environ.get("PIP_INDEX_URL", idx))
    if parts.scheme == "http" and parts.hostname:
        host = parts.hostname
        old = _AMBIENT_PKG_ENV.get("PIP_TRUSTED_HOST") or ""
        hosts = [h.strip() for h in old.split(",") if h.strip()]
        if host not in hosts:
            hosts.append(host)
        os.environ["PIP_TRUSTED_HOST"] = ",".join(hosts)
        uv_host = _AMBIENT_PKG_ENV.get("UV_INSECURE_HOST") or host
        os.environ["UV_INSECURE_HOST"] = uv_host
    else:
        if _AMBIENT_PKG_ENV.get("PIP_TRUSTED_HOST"):
            os.environ["PIP_TRUSTED_HOST"] = _AMBIENT_PKG_ENV["PIP_TRUSTED_HOST"]
        else:
            os.environ.pop("PIP_TRUSTED_HOST", None)
        if _AMBIENT_PKG_ENV.get("UV_INSECURE_HOST"):
            os.environ["UV_INSECURE_HOST"] = _AMBIENT_PKG_ENV["UV_INSECURE_HOST"]
        else:
            os.environ.pop("UV_INSECURE_HOST", None)


def sync_hf_constants() -> None:
    """huggingface_hub 的常量在导入时固化，这里同步一次，让运行期改镜像也能生效。"""
    try:
        import huggingface_hub.constants as C

        endpoint = os.environ.get("HF_ENDPOINT")
        if endpoint and hasattr(C, "ENDPOINT"):
            C.ENDPOINT = endpoint
            _P = getattr(C, "_HUGGINGFACE_CO_URL_TEMPLATE", None)
            if _P:
                try:
                    C._HUGGINGFACE_CO_URL_TEMPLATE = endpoint + "/{repo_id}/resolve/{revision}/{filename}"
                except Exception:
                    pass
        cache = os.environ.get("HF_HUB_CACHE")
        if cache and hasattr(C, "HF_HUB_CACHE"):
            C.HF_HUB_CACHE = cache
            if hasattr(C, "HF_HUB_CACHE_METADATA"):
                C.HF_HUB_CACHE_METADATA = cache
        if hasattr(C, "HF_HOME") and os.environ.get("HF_HOME"):
            C.HF_HOME = os.environ["HF_HOME"]
        # 超时同样是导入时固化的常量，运行期改设置要一起同步
        for env_key, const_key in (
            ("HF_HUB_DOWNLOAD_TIMEOUT", "HF_HUB_DOWNLOAD_TIMEOUT"),
            ("HF_HUB_ETAG_TIMEOUT", "HF_HUB_ETAG_TIMEOUT"),
        ):
            raw = os.environ.get(env_key)
            if raw and hasattr(C, const_key):
                try:
                    setattr(C, const_key, int(raw))
                except (TypeError, ValueError):
                    pass
    except Exception:
        pass
