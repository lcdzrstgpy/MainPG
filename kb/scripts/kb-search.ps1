# kb-search.ps1 — 问题知识库秒查
# 用法：
#   kb-search.ps1 PySide6
#   kb-search.ps1 "#打包"
#   kb-search.ps1 缓存 删除 -All     # -All 时连 docs 子目录(plans/specs)一起搜
# 说明：多个词为「或」匹配。默认只搜 INDEX + kb/ + docs 顶层（排查类文档），
#       docs 的 plans/specs/security 等设计目录噪声大，默认跳过。

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$Query
)
# 手动解析 -All（ValueFromRemainingArguments 会把它当关键词收进来）
$All = $false
$kept = @()
foreach ($q in $Query) {
    if ($q -eq '-All' -or $q -eq '--all') { $All = $true } else { $kept += $q }
}
$Query = $kept

$ErrorActionPreference = 'SilentlyContinue'
$kbRoot   = Split-Path -Parent $PSScriptRoot      # ...\kb
$projRoot = Split-Path -Parent $kbRoot            # ...\MainPG
$docsRoot = Join-Path $projRoot 'docs'

# 清洗为纯关键词（去掉 #），构造「或」正则
$terms = $Query | ForEach-Object { $_ -replace '^\s*#', '' } | Where-Object { $_ -ne '' }
if (-not $terms) { Write-Host "请提供关键词或 #标签" -ForegroundColor Yellow; exit 1 }
$pattern = ($terms | ForEach-Object { [regex]::Escape($_) }) -join '|'

# 待搜文件集：kb 全量；docs 默认仅顶层
$kbFiles = Get-ChildItem -Path $kbRoot -Recurse -File -Include *.md | Where-Object { $_.FullName -notmatch '\\scripts\\' }
if ($All) {
    $docFiles = Get-ChildItem -Path $docsRoot -Recurse -File -Include *.md, *.txt
} else {
    $docFiles = Get-ChildItem -Path $docsRoot -File -Include *.md, *.txt
}
$searchFiles = @($kbFiles) + @($docFiles)

Write-Host "`n===== 检索: $($terms -join ' , ') $(if($All){'[全量]'}) =====" -ForegroundColor Cyan

# 1) INDEX 命中
$index = Join-Path $kbRoot 'INDEX.md'
if (Test-Path $index) {
    $hits = Select-String -Path $index -Pattern $pattern
    Write-Host "`n-- INDEX.md 命中 ($($hits.Count)) --" -ForegroundColor Green
    if ($hits) { $hits | ForEach-Object { Write-Host ("  L{0}: {1}" -f $_.LineNumber, $_.Line.Trim()) } }
}

# 2) 文件名命中
$nameHits = $searchFiles | Where-Object { $_.Name -match $pattern }
Write-Host "`n-- 文件名命中 ($($nameHits.Count)) --" -ForegroundColor Green
$nameHits | ForEach-Object { Write-Host ("  {0}" -f $_.FullName.Replace($projRoot + '\', '')) }

# 3) 正文命中（排除 INDEX 自身）
$contentHits = $searchFiles |
    Where-Object { $_.Name -ne 'INDEX.md' } |
    Select-String -Pattern $pattern
Write-Host "`n-- 正文命中 ($($contentHits.Count)) --" -ForegroundColor Green
$contentHits | Group-Object Path | ForEach-Object {
    Write-Host ("  > {0}" -f $_.Name.Replace($projRoot + '\', '')) -ForegroundColor Yellow
    $_.Group | Select-Object -First 3 | ForEach-Object {
        Write-Host ("      L{0}: {1}" -f $_.LineNumber, $_.Line.Trim())
    }
    if ($_.Group.Count -gt 3) { Write-Host ("      ... 另有 {0} 处" -f ($_.Group.Count - 3)) }
}
Write-Host "`n===== 结束 =====" -ForegroundColor Cyan
