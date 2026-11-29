# Dettato Studio 一键初始化
#
# 用法（在项目根目录）：
#   powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -SkipWeights
#   powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -Cuda
#   powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -UpdateDettato
#   powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -Python 3.12 -Index https://pypi.tuna.tsinghua.edu.cn/simple
#
# 也可以直接双击项目根目录的 setup.bat。
#
# 前置条件：本机已装好 uv。这一步需要你自己完成——uv 的安装位置、镜像和 PATH
# 因机器而异，脚本不替你装，只在缺失时把命令打出来。
#   winget install --id=astral-sh.uv -e
#   或：powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
#
# 脚本会：建 .venv → 装界面依赖 → 装 dettato（GitHub）→ 下载权重 → 自检 → 启动界面。
# 全程可重复执行：已有的虚拟环境、已装的包、已下好的文件都会跳过。

param(
    [switch]$SkipWeights,
    [switch]$NoStart,
    [switch]$UpdateDettato,
    [switch]$Cuda,
    [string]$Python = "",
    [string]$Index = ""
)

# 用 Continue 而不是 Stop：uv 会把进度和警告写到 stderr，一旦用户把输出重定向到
# 日志（setup.bat > log.txt 2>&1），Stop 会把每一行 stderr 变成终止性错误，
# 脚本装到一半就断。所有原生命令改用 $LASTEXITCODE 判断，失败处显式 throw。
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

# 编码交给系统默认代码页。PS 5.1 里手动切 65001 + 改输出编码，会让管道传给
# python 的内容带上 U+FEFF（SyntaxError），比不改更糟。脚本自带 BOM，
# Write-Host 的中文由 PowerShell 按 Unicode 自己渲染；传给 python 的内联代码只用 ASCII。

function Say($text) { Write-Host $text }
function Step($n, $text) { Write-Host "[$n/5] $text" -ForegroundColor Cyan }
function Ok($text) { Write-Host "      $text" -ForegroundColor Green }
function Warn($text) { Write-Host "      $text" -ForegroundColor Yellow }
function Bad($text) { Write-Host "      $text" -ForegroundColor Red }

Write-Host ""
Write-Host "== Dettato Studio 一键初始化 ==" -ForegroundColor Cyan
Write-Host "工作目录: $root"
Write-Host ""

# ---------------------------------------------------------------- 0. 前置检查
$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    $cand = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (Test-Path $cand) {
        $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
        $uv = Get-Command uv -ErrorAction SilentlyContinue
    }
}
if (-not $uv) {
    Bad "没有找到 uv。请先自己装好 uv（这一步不代劳），再重新运行本脚本："
    Say ""
    Say "    winget install --id=astral-sh.uv -e"
    Say "  或"
    Say '    powershell -c "irm https://astral.sh/uv/install.ps1 | iex"'
    Say ""
    Say "  装完如果当前窗口还找不到，关掉重开一个终端（PATH 需要刷新）。"
    Say ""
    exit 2
}
Ok ((uv --version) -join " ")

# 包源：参数 > app_settings.json > 官方
$cfgFile = Join-Path $root "app_settings.json"
$cfg = $null
if (Test-Path $cfgFile) {
    try { $cfg = Get-Content $cfgFile -Raw -Encoding UTF8 | ConvertFrom-Json } catch { $cfg = $null }
}
if (-not $Index -and $cfg -and $cfg.py_index) { $Index = $cfg.py_index }
if (-not $Index) { $Index = "https://pypi.org/simple" }
Say "Python 包源: $Index"

# Python 版本：参数 > .python-version > 交给 uv 自己挑
if (-not $Python) {
    $vf = Join-Path $root ".python-version"
    if (Test-Path $vf) {
        $Python = (Get-Content $vf -TotalCount 1).Trim()
        if (-not $Python) { $Python = "" }
    }
}

# uv 0.5+ 用 --default-index；老版本只认 --index-url
$uvIndexFlag = "--index-url"
$uvHelp = & uv pip install --help 2>$null
if ($uvHelp -match "--default-index") { $uvIndexFlag = "--default-index" }

# ---------------------------------------------------------------- 1. 虚拟环境
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Step 1 "创建虚拟环境 .venv"
    if ($Python) {
        Ok "Python $Python（来自 .python-version / -Python）"
        uv venv --python $Python .venv
    } else {
        uv venv .venv
    }
    if (-not (Test-Path $py)) { throw "虚拟环境创建失败：$py 不存在" }
} else {
    $ver = & $py -c "import sys; print(sys.version.split()[0])"
    Step 1 "复用已有虚拟环境（Python $ver）"
}
Ok "解释器: $py"

# ---------------------------------------------------------------- 2. 界面依赖
Step 2 "安装运行依赖（音频库 / torch）"
uv pip install --python $py $uvIndexFlag "$Index" -e .
if ($LASTEXITCODE -ne 0) {
    Warn "用 $Index 装不上（exit $LASTEXITCODE），改用官方 PyPI 再试一次…"
    uv pip install --python $py --default-index "https://pypi.org/simple" -e .
    if ($LASTEXITCODE -ne 0) {
        Bad "依赖安装失败（exit $LASTEXITCODE）。换个包源再试，例如："
        Say ""
        Say "    powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1 -Index https://mirrors.aliyun.com/pypi/simple"
        Say ""
        exit 3
    }
}
Ok "依赖已就绪"

# ---------------------------------------------------------------- 3. dettato
Step 3 "安装 dettato（转写内核，来自 GitHub）"
$hasDettato = "0"
try {
    $hasDettato = (& $py -c "import importlib.util as u; print('1' if u.find_spec('dettato') else '0')").Trim()
} catch { $hasDettato = "0" }

if ($hasDettato -ne "1" -or $UpdateDettato) {
    if ($hasDettato -eq "1") { Ok "按要求强制重新安装最新提交" } else { Ok "首次安装，体积很小（几 MB）" }
    uv pip install --python $py $uvIndexFlag "$Index" --reinstall-package dettato "dettato @ git+https://github.com/kobimusic/dettato"
    if ($LASTEXITCODE -ne 0) { Warn "dettato 没装上（exit $LASTEXITCODE）。GitHub 不通的话可以在界面里稍后重试。" }
} else {
    $dv = (& $py -c "import importlib.metadata as m; print(m.version('dettato'))").Trim()
    Ok "已安装 dettato v$dv（想更新就用 -UpdateDettato，或在界面里点「检查」）"
}

# ---------------------------------------------------------------- 4. 权重
Step 4 "模型权重（约 108 MB，支持断点续传）"
if ($SkipWeights) {
    Warn "已跳过。之后可在界面里点「下载权重」，或再跑一次不带 -SkipWeights 的本脚本。"
} else {
    $env:PYTHONPATH = Join-Path $root "src"
    $dl = @'
from dettato_gui import config, weights

cfg = config.load()
config.apply_env(cfg)
root = config.weights_root(cfg)
root.mkdir(parents=True, exist_ok=True)
state = {"last": -1}

def emit(kind, payload):
    if kind == "log":
        print("   " + str(payload), flush=True)
        return
    pct = int(float(payload.get("overall") or 0) * 100)
    if pct != state["last"] and pct % 5 == 0:
        state["last"] = pct
        print("    %3d%%  %s" % (pct, payload.get("current_text") or ""), flush=True)

ok = weights.download(root, cfg.get("hf_endpoint"), emit)
print("dir: " + str(root))
raise SystemExit(0 if ok else 1)
'@
    $dl | & $py -
    if ($LASTEXITCODE -ne 0) {
        Warn "权重没下完。断点已经保留，重跑本脚本或点界面上的「下载权重」会接着下。"
    }
}

# 可选：顺手把 torch 换成 CUDA 版
if ($Cuda) {
    Step 4 "切换 CUDA 版 PyTorch（约 2 GB，可断点续传）"
    & $py (Join-Path $root "app.py") --install-cuda
    if ($LASTEXITCODE -ne 0) { Warn "CUDA 版没装成，界面里仍可用 CPU。" }
}

# ---------------------------------------------------------------- 5. 自检
Step 5 "自检"
$env:PYTHONPATH = Join-Path $root "src"
$check = @'
import importlib.metadata as md
def ver(n):
    try:
        return md.version(n)
    except Exception:
        return "未安装"
print("      python   " + __import__("sys").version.split()[0])
print("      dettato  " + ver("dettato"))
print("      torch    " + ver("torch"))
print("      shell    velluwork-kit (no third-party deps)")
try:
    import torch
    print("      cuda     " + ("ok - " + torch.cuda.get_device_name(0) if torch.cuda.is_available() else "not enabled (CPU mode)"))
except Exception as exc:
    print("      cuda     failed: " + str(exc))
'@
$check | & $py -

Write-Host ""
Write-Host "初始化完成。" -ForegroundColor Cyan

if ($NoStart) {
    Say "已按 -NoStart 跳过启动。手动启动：run.bat"
    exit 0
}

Say "正在启动界面…（关掉浏览器标签页不会中断任务）"
Say ""
$env:PYTHONPATH = Join-Path $root "src"
& $py (Join-Path $root "app.py")
exit $LASTEXITCODE
