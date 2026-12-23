# kb-new.ps1 — 按模板新建一条 issue
# 用法：
#   kb-new.ps1 "采集批次自动清理未落库" -Module product_processing -Tags "#bug #采集批次"
# 说明：生成 kb/issues/<日期>-<标题>.md，并提示去 INDEX.md 追加一行。

param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Title,
    [string]$Module = '',
    [string]$Tags = ''
)

$ErrorActionPreference = 'Stop'
$kbRoot   = Split-Path -Parent $PSScriptRoot
$issuesDir = Join-Path $kbRoot 'issues'
$template  = Join-Path $issuesDir '_TEMPLATE.md'

if (-not (Test-Path $template)) { throw "找不到模板: $template" }

# 文件名：日期-标题（去掉非法字符）
$date = Get-Date -Format 'yyyy-MM-dd'
$safe = ($Title -replace '[\\/:*?"<>|]', ' ').Trim() -replace '\s+', '-'
$target = Join-Path $issuesDir ("{0}-{1}.md" -f $date, $safe)

if (Test-Path $target) { throw "已存在: $target" }

$body = Get-Content $template -Raw -Encoding UTF8
$body = $body -replace '(?m)^# .*现象概括.*$', "# $Title"
$body = $body -replace '(?m)^- 日期：.*$', "- 日期：$date"
if ($Module) { $body = $body -replace '(?m)^- 模块：.*$', "- 模块：$Module" }
if ($Tags)   { $body = $body -replace '(?m)^- 标签：.*$', "- 标签：$Tags" }

# 用 UTF-8 无 BOM 写入（避免中文乱码）
$utf8 = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($target, $body, $utf8)

$m = if ($Module) { $Module } else { '模块' }
$t = if ($Tags) { $Tags } else { '#标签' }

Write-Host "`n已创建: $target" -ForegroundColor Green
Write-Host "下一步：在 kb\INDEX.md 的表格末尾追加一行，例如：" -ForegroundColor Cyan
Write-Host ("  | {0} | {1} | <现象关键词> | <一句话根因> | {2} | [issues/{3}-{4}.md](issues/{3}-{4}.md) |" -f $date, $m, $t, $date, $safe) -ForegroundColor Gray
