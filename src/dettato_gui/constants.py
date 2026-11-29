"""集中存放不随运行状态变化的常量。"""

from __future__ import annotations

# Dettato 四个子模型对应的 Hugging Face 仓库（与 dettato/hub.py 中的 REPOS 保持一致）
REPOS: dict[str, str] = {
    "transcriber": "kobimusic/dettato",
    "evidence": "kobimusic/dettato-evidence",
    "grouper": "kobimusic/dettato-grouper",
    "drums": "kobimusic/dettato-drums",
}

REPO_LABELS: dict[str, str] = {
    "transcriber": "声学转写器",
    "evidence": "证据修正器",
    "grouper": "乐器分组器",
    "drums": "鼓组识别器",
}

REPO_PARAMS: dict[str, str] = {
    "transcriber": "15.3M",
    "evidence": "4.9M",
    "grouper": "2.9M",
    "drums": "5.0M",
}

# 每个仓库运行所需的最小文件集
MODEL_FILES: tuple[str, ...] = ("config.json", "model.safetensors")

AUDIO_EXTS: tuple[str, ...] = (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aiff", ".aif", ".opus")

# PyTorch 官方 wheel 源：RTX 50 系（Blackwell / sm_120）需要 cu128 及以上。
# 注意：这些源里的版本**通常落后于 PyPI**（例如 PyPI 已到 2.15.0+cpu，cu128 只到 2.11.0），
# 所以装 CUDA 版时必须显式指定版本号，否则 `--upgrade torch` 会因为"本机更新"而空转。
# 这里只存"基址"，具体轮子页面是 <基址>/<flavor>/，flavor 见 TORCH_FLAVORS。
DEFAULT_TORCH_BASE = "https://download.pytorch.org/whl"

TORCH_FLAVORS: tuple[str, ...] = ("cu130", "cu128", "cu126", "cpu")

# 按 PEP 503 提供 /<包名>/ 页面的 PyTorch 轮子镜像（已实测可解析出 win/cp314 轮子）。
# 注意：阿里云/清华的 pytorch-wheels 是网页下载页，不是 pip 索引，所以没有收录。
TORCH_BASES = {
    "官方 download.pytorch.org": DEFAULT_TORCH_BASE,
    "上海交大镜像": "https://mirror.sjtu.edu.cn/pytorch-wheels",
    "南京大学镜像": "https://mirrors.nju.edu.cn/pytorch/whl",
}

CUSTOM_TORCH_LABEL = "自定义…"

# 轮子直链镜像：这些站不是 PEP 503 索引（没有 /torch/ 列表页），不能拿来做版本解析，
# 但原样镜像了同样的 whl 文件。解析仍走上交/官方，**下载**可以借它们提速。
# 只在 HEAD 拿到的 Content-Length 与索引一致时才用，避免下到别的东西。
DL_MIRRORS: tuple[str, ...] = (
    "https://mirrors.aliyun.com/pytorch-wheels",
)

# 候选顺序：新驱动优先 cu130（CUDA 13），否则退到 cu128（CUDA 12.8）
CUDA_INDEX_ORDER: tuple[str, ...] = ("cu130", "cu128")

# 各 CUDA 运行时要求的最低 NVIDIA 驱动主版本
CUDA_MIN_DRIVER: dict[str, int] = {"cu130": 580, "cu128": 525, "cu126": 525}

# Hugging Face Hub 协议兼容的下载源。key 是界面显示名，value 是 endpoint。
# 只放确实按 HF Hub 协议提供 /api/models 与 /resolve 路由的地址，
# 否则切过去只会得到 404，不如让用户自己填自定义。
ENDPOINTS = {
    "官方 huggingface.co": "https://huggingface.co",
    "镜像 hf-mirror.com": "https://hf-mirror.com",
}

CUSTOM_ENDPOINT_LABEL = "自定义…"

DEFAULT_ENDPOINT = "https://huggingface.co"

# pip / uv 用的 Python 包索引（PEP 503 simple 页面）。全部实测可达。
PYPI_INDEXES = {
    "官方 PyPI": "https://pypi.org/simple",
    "清华 TUNA": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "阿里云": "https://mirrors.aliyun.com/pypi/simple",
    "中科大 USTC": "https://mirrors.ustc.edu.cn/pypi/simple",
    "腾讯云": "https://mirrors.cloud.tencent.com/pypi/simple",
    "华为云": "https://repo.huaweicloud.com/repository/pypi/simple",
}

CUSTOM_INDEX_LABEL = "自定义…"

DEFAULT_PYPI_INDEX = "https://pypi.org/simple"

# 包安装的弱网默认值（pip/uv）。pip 官方默认超时 15s、重试 5 次。
PKG_DEFAULTS = {"py_timeout": 60, "py_retries": 5}

# 弱网默认值：官方默认超时只有 10 秒，跨境链路经常不够用
NET_DEFAULTS = {"hf_timeout": 30, "hf_retries": 3}

DEVICE_CHOICES = {
    "auto": "自动（有 GPU 就用 GPU）",
    "cuda": "GPU / CUDA（强制）",
    "cpu": "CPU（强制）",
}
