#!/usr/bin/env bash
# Dettato Studio 环境初始化（uv），Linux / macOS
# 用法: bash scripts/init.sh [--weights]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

WITH_WEIGHTS=0
[ "${1:-}" = "--weights" ] && WITH_WEIGHTS=1

echo "== Dettato Studio 初始化 =="
echo "工作目录: $ROOT"

if ! command -v uv >/dev/null 2>&1; then
  echo "[1/4] 安装 uv…"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
echo "[1/4] uv: $(uv --version)"

if [ ! -x ".venv/bin/python" ]; then
  echo "[2/4] 创建虚拟环境…"
  uv venv --python 3.12 .venv
else
  echo "[2/4] 复用已有 .venv ($(.venv/bin/python -V))"
fi

echo "[3/4] 安装界面依赖…"
uv pip install --python .venv/bin/python -e .

if ! .venv/bin/python -c "import importlib.util as u,sys; sys.exit(0 if u.find_spec('dettato') else 1)"; then
  echo "      安装 dettato…"
  uv pip install --python .venv/bin/python "dettato @ git+https://github.com/kobimusic/dettato"
fi

if [ "$WITH_WEIGHTS" = "1" ]; then
  echo "[4/4] 下载权重到 models/…"
  PYTHONPATH="$ROOT/src" .venv/bin/python - <<'PY'
from dettato_gui import config, weights
cfg = config.load(); config.apply_env(cfg)
root = config.weights_root(cfg); root.mkdir(parents=True, exist_ok=True)
ok = weights.download(root, cfg.get('hf_endpoint'), lambda k, v: print(v if k == 'log' else v[0]))
print('完成，目录：', root) if ok else print('下载未完成，可稍后在界面重试')
PY
else
  echo "[4/4] 跳过权重下载（可在界面里点「下载权重」或「从本地缓存导入」）"
fi

echo ""
echo "初始化完成。启动： bash run.sh"
