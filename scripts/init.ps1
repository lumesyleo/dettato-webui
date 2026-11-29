# 兼容入口：老文档里让大家跑 scripts\init.ps1，这里转交给 bootstrap.ps1。
#
# 差别只有两点：
#   - 不再替你安装 uv（uv 的安装位置与 PATH 因机器而异，由你自己装）；
#   - 默认不启动界面（-Weights 只影响是否顺手下权重）。
# 新用户直接用 setup.bat 或 scripts\bootstrap.ps1 即可。

param(
    [switch]$Weights,
    [string]$Python = "",
    [string]$Index = ""
)

$forward = @("-NoStart")
if ($Weights) {
    # 带 -Weights 才下权重，保持老脚本的行为
} else {
    $forward += "-SkipWeights"
}
if ($Python) { $forward += @("-Python", $Python) }
if ($Index) { $forward += @("-Index", $Index) }

& (Join-Path $PSScriptRoot "bootstrap.ps1") @forward
exit $LASTEXITCODE
