# Build the local workbench distribution (PyInstaller onedir + zip + Inno Setup installer).
# Usage: powershell -ExecutionPolicy Bypass -File build_installer.ps1 -Version 1.1.0
# Security: local credential files are never copied into public artifacts.
# Set MAINPG_RELEASE_SIGNING_KEY_PATH only for signed release-manifest generation.
# NOTE: keep this file ASCII-only to avoid PowerShell 5 (ANSI) encoding issues.

param(
    # SemVer 2.0.0, kept in parity with wh_local.app_update.SemanticVersion.
    [ValidatePattern('^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-(?:(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*))?(?:\+(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\z')]
    [string]$Version = "1.1.0",
    [string]$InstallerUrl = "",
    [switch]$Mandatory,
    [string]$ReleaseNotes = "",
    [string]$PublishedAt = "",
    # Incremental patch: previous dist\MainPG directory + upload base URL.
    # When PatchFromDir is set, build_installer.ps1 also produces the signed
    # patch-manifest.json plus the changed files under dist\patch-<Version>.
    [string]$PatchFromDir = "",
    [string]$PatchBaseUrl = "",
    # Fast iteration mode for small hotfixes: reuse built ClipForge artifact,
    # keep PyInstaller cache, and skip the unused portable zip.
    [switch]$Fast
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Reproducible build isolation: never let unrelated packages from the Windows
# user's roaming site-packages leak into PyInstaller analysis or the bundle.
$env:PYTHONNOUSERSITE = "1"

if (-not $PublishedAt) { $PublishedAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ") }

# This module is bundled by PyInstaller and is the runtime's build metadata.
$runtimeConfig = Join-Path $PSScriptRoot "wh_local\config.py"
# PowerShell 5's Get-Content/Set-Content use the system ANSI code page and write a
# UTF-8 BOM, which corrupts non-ASCII source comments on every build. Use explicit
# UTF-8 (no BOM) file IO instead.
$configText = [IO.File]::ReadAllText($runtimeConfig, [Text.Encoding]::UTF8)
$versionPattern = '(?m)^APP_VERSION = "[^"\r\n]*"(?=\r?$)'
$versionMatch = [regex]::Match($configText, $versionPattern)
if (-not $versionMatch.Success) { throw "APP_VERSION metadata entry missing from $runtimeConfig" }
$updatedConfig = [regex]::Replace($configText, $versionPattern, "APP_VERSION = `"$Version`"", 1)
[IO.File]::WriteAllText($runtimeConfig, $updatedConfig, [Text.UTF8Encoding]::new($false))

# Pin the interpreter that has the packaging dependencies (override with WH_PYTHON);
# avoids interference from other Pythons in PATH.
$python = $null
if ($env:WH_PYTHON -and (Test-Path $env:WH_PYTHON)) { $python = $env:WH_PYTHON }
if (-not $python) {
    $python = @(
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "C:\ProgramData\miniconda3\python.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $python) { throw "Python not found (set WH_PYTHON to an interpreter with PyInstaller/uvicorn/qcloud_cos)" }
Write-Host "[build] using Python: $python"

# Preserve the currently built runtime before PyInstaller replaces dist\MainPG.
# It becomes the automatic incremental-patch baseline for the next version.
$autoPatchBaseline = ""
$autoPatchFromVersion = ""
$currentDist = Join-Path $PSScriptRoot "dist\MainPG"
$autoPatchSource = if ($PatchFromDir) { $PatchFromDir } else { $currentDist }
if (Test-Path -LiteralPath $autoPatchSource -PathType Container) {
    $sourceVersionJson = Join-Path $autoPatchSource "version.json"
    if (Test-Path -LiteralPath $sourceVersionJson -PathType Leaf) {
        try {
            $autoPatchFromVersion = [string](Get-Content -Raw -LiteralPath $sourceVersionJson | ConvertFrom-Json).version
        } catch {
            $autoPatchFromVersion = ""
        }
    }
    if ($autoPatchFromVersion -and $autoPatchFromVersion -ne $Version) {
        $autoPatchBaseline = Join-Path $PSScriptRoot "dist\_patch-baseline"
        if (Test-Path -LiteralPath $autoPatchBaseline) {
            Remove-Item -LiteralPath $autoPatchBaseline -Recurse -Force
        }
        Copy-Item -LiteralPath $autoPatchSource -Destination $autoPatchBaseline -Recurse -Force
        Write-Host "[build] preserved patch baseline: $autoPatchFromVersion"
    }
}

# Preserve the already-encrypted credential blobs before PyInstaller replaces
# dist\MainPG. The plaintext *.local.json sources are gitignored and may be
# absent on a release machine; in that case the previous *.enc (encrypted with
# the same fixed AEAD key) is reused so the installer never silently loses
# media-publishing / collection credentials.
$credBackupDir = Join-Path $PSScriptRoot "dist\_cred-backup"
$existingDist = Join-Path $PSScriptRoot "dist\MainPG"
if (Test-Path -LiteralPath $existingDist -PathType Container) {
    if (Test-Path -LiteralPath $credBackupDir) { Remove-Item -LiteralPath $credBackupDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $credBackupDir | Out-Null
    foreach ($credName in @("cos.enc", "onebound.enc")) {
        $srcEnc = Join-Path $existingDist $credName
        if (Test-Path -LiteralPath $srcEnc -PathType Leaf) {
            Copy-Item -LiteralPath $srcEnc -Destination (Join-Path $credBackupDir $credName) -Force
        }
    }
}

# 1. Build the frontend
Write-Host "[build] building web-frontend ..."
Push-Location ..\web-frontend
npm run build
if ($LASTEXITCODE -ne 0) { throw "frontend build failed" }
Pop-Location

# 1b. Build the vendored ClipForge application as a local-only sidecar. The
# output is copied into the MainPG bundle below with its own Node runtime, so
# customer machines never need a globally installed Node or pnpm.
$clipforgeRoot = Join-Path $PSScriptRoot "..\integrations\clipforge"
if (-not (Test-Path -LiteralPath $clipforgeRoot -PathType Container)) {
    throw "vendored ClipForge source missing: $clipforgeRoot"
}
$pnpmCommand = Get-Command pnpm -ErrorAction SilentlyContinue
if (-not $pnpmCommand) { throw "pnpm 10+ is required to build the embedded ClipForge sidecar" }
$nodeCommand = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCommand) { throw "Node 20+ is required to build the embedded ClipForge sidecar" }
Write-Host "[build] building embedded ClipForge sidecar ..."
# The publication/verification CLI lives in the ClipForge source tree and must be
# invoked with that tree as the current directory so its publish source root is right.
$clipforgePrepareScript = Join-Path $clipforgeRoot "scripts\prepare-mainpg-sidecar.mjs"
# A dedicated publish root keeps the immutable artifact outside both the Next
# build output and the vendored source tree, so `next build` can never clean it.
$clipforgePublishRoot = Join-Path $PSScriptRoot "outputs\wh-local\clipforge"
$clipforgeCurrentPath = Join-Path $clipforgePublishRoot "current.json"
$clipforgeReused = $false
if ($Fast -and (Test-Path -LiteralPath $clipforgeCurrentPath -PathType Leaf)) {
    $clipforgeCurrent = Get-Content -LiteralPath $clipforgeCurrentPath -Raw | ConvertFrom-Json
    $clipforgePublishedApp = Join-Path $clipforgePublishRoot $clipforgeCurrent.relativePath
    if (Test-Path -LiteralPath $clipforgePublishedApp -PathType Container) {
        & $nodeCommand.Source $clipforgePrepareScript --verify-root $clipforgePublishedApp
        if ($LASTEXITCODE -ne 0) { throw "ClipForge artifact verification failed" }
        Write-Host "[build] fast mode: reusing existing ClipForge artifact"
        $clipforgeReused = $true
    }
}
if (-not $clipforgeReused) {
    Push-Location $clipforgeRoot
    if ($env:CLIPFORGE_SKIP_INSTALL -ne "1") {
        & $pnpmCommand.Source install --frozen-lockfile
        if ($LASTEXITCODE -ne 0) { throw "ClipForge dependency installation failed" }
    }
    & $pnpmCommand.Source build
    if ($LASTEXITCODE -ne 0) { throw "ClipForge build failed" }
    & $nodeCommand.Source $clipforgePrepareScript --output-root $clipforgePublishRoot
    if ($LASTEXITCODE -ne 0) { throw "ClipForge artifact publication failed" }
    $clipforgeCurrent = Get-Content -LiteralPath $clipforgeCurrentPath -Raw | ConvertFrom-Json
    $clipforgePublishedApp = Join-Path $clipforgePublishRoot $clipforgeCurrent.relativePath
    & $nodeCommand.Source $clipforgePrepareScript --verify-root $clipforgePublishedApp
    if ($LASTEXITCODE -ne 0) { throw "ClipForge artifact verification failed" }
    Pop-Location
}

# 2. Ensure PyInstaller
& $python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('PyInstaller') else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[build] installing PyInstaller ..."
    & $python -m pip install pyinstaller
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller install failed" }
}

# 3. DirectML GPU acceleration for the bundled super-resolution (Windows builds).
# workbench.spec collects the "onnxruntime" package from THIS interpreter, so the
# DirectML build must be the one installed here. onnxruntime-directml and
# onnxruntime both ship the same "onnxruntime" module (official guidance: pick
# one). rapidocr/rembg only need that module at runtime, so: uninstall the CPU
# build, install the DirectML build with --no-deps, then verify both still
# import. DirectML covers NVIDIA / AMD / Intel GPUs and needs no CUDA, so end
# users install nothing beyond the normal graphics driver.
# Runtime side: wh_local/media_enhance.py::_select_providers() auto-detects
# DmlExecutionProvider (env WH_POD_IMAGE_ENHANCE_DEVICE=cpu forces CPU).
# If this swap ever breaks the build machine, restore it with:
#   $python -m pip install --force-reinstall onnxruntime
& $python -c "import onnxruntime, sys; sys.exit(0 if 'DmlExecutionProvider' in onnxruntime.get_available_providers() else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "[build] switching onnxruntime -> onnxruntime-directml (GPU: NVIDIA/AMD/Intel) ..."
    & $python -m pip uninstall -y onnxruntime
    & $python -m pip install --no-deps "onnxruntime-directml>=1.20,<2"
    if ($LASTEXITCODE -ne 0) { throw "onnxruntime-directml install failed" }
    & $python -c "import onnxruntime, rapidocr_onnxruntime"
    if ($LASTEXITCODE -ne 0) { throw "onnxruntime/rapidocr import failed after DirectML swap; restore CPU build with: pip install --force-reinstall onnxruntime" }
}

# 4. PyInstaller bundle (onedir -> dist\MainPG)
Write-Host "[build] running PyInstaller ..."
$pyiArgs = @("workbench.spec", "--noconfirm")
if (-not $Fast) { $pyiArgs += "--clean" }
& $python -m PyInstaller @pyiArgs
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$dist = Join-Path $PSScriptRoot "dist\MainPG"
if (-not (Test-Path $dist)) { throw "bundle output missing: $dist" }

# 4a. Fail the build when runtime assets did not make it into the bundle.
# Missing files only surface on the customer machine (1.6.x shipped without
# data_collection/migrations/004_plugin_devices.sql -> "backend failed to start",
# 1.6.7 shipped without the browser extension -> "no extracted plugin directory").
$requiredPaths = @(
    "MainPG.exe",
    "_internal\web-frontend\dist\index.html",
    "_internal\browser-extension\manifest.json",
    "_internal\wh_local\data",
    "_internal\launcher\assets\splash"
)
$missing = @($requiredPaths | Where-Object { -not (Test-Path -LiteralPath (Join-Path $dist $_) ) })
Get-ChildItem -Path (Join-Path $PSScriptRoot "wh_local") -Recurse -Filter "*.sql" -File |
    Where-Object { $_.FullName -like "*\migrations\*" } |
    ForEach-Object {
        $rel = $_.FullName.Substring($PSScriptRoot.Length + 1)
        if (-not (Test-Path -LiteralPath (Join-Path $dist ("_internal\" + $rel)) -PathType Leaf)) {
            $missing += $rel
        }
    }
Get-ChildItem -Path (Join-Path $PSScriptRoot "wh_local\modules\product_processing\templates") -Filter "*.xlsx" -File -ErrorAction SilentlyContinue |
    ForEach-Object {
        $rel = "_internal\wh_local\modules\product_processing\templates\" + $_.Name
        if (-not (Test-Path -LiteralPath (Join-Path $dist $rel) -PathType Leaf)) {
            $missing += $rel
        }
    }
# 4b. 模块目录里的运行期数据文件（scene_props.json、content_reference_sources.json 等）
# 与 tools/ 素材：漏掉不会让打包失败，但会让功能在客户机上直接崩或退化。
Get-ChildItem -Path (Join-Path $PSScriptRoot "wh_local\modules") -Recurse -File |
    Where-Object { $_.Extension -in @(".json", ".csv") -and $_.Name -notlike "*.local.json" } |
    ForEach-Object {
        $rel = $_.FullName.Substring($PSScriptRoot.Length + 1)
        if (-not (Test-Path -LiteralPath (Join-Path $dist ("_internal\" + $rel)) -PathType Leaf)) {
            $missing += $rel
        }
    }
if (-not (Test-Path -LiteralPath (Join-Path $dist "_internal\tools\presets") -PathType Container)) {
    $missing += "_internal\tools\presets"
}
if ($missing.Count -gt 0) {
    throw "bundle is missing required assets: $($missing -join ', ')"
}
Write-Host "[build] verified bundled assets (frontend, extension, migrations, templates, module data, tools, splash, data)"

# Ship the verified, immutable artifact plus the exact Node executable that built
# it. This is intentionally a copied build artifact, not a Git submodule/reference
# and not a dependency on a customer-installed Node runtime. The artifact already
# carries its media modules (ffmpeg-static / @ffprobe-installer), so no manual
# media copy is needed here.
$clipforgeBundle = Join-Path $dist "clipforge"
$clipforgeApp = Join-Path $clipforgeBundle "app"
New-Item -ItemType Directory -Force -Path $clipforgeBundle | Out-Null
Copy-Item -LiteralPath $clipforgePublishedApp -Destination $clipforgeApp -Recurse -Force
if (-not (Test-Path -LiteralPath (Join-Path $clipforgeApp "server.js") -PathType Leaf)) {
    throw "Packaged ClipForge app root is missing server.js"
}
& $nodeCommand.Source $clipforgePrepareScript --verify-root $clipforgeApp
if ($LASTEXITCODE -ne 0) { throw "Packaged ClipForge app verification failed" }
Copy-Item -LiteralPath $nodeCommand.Source -Destination (Join-Path $clipforgeBundle "node.exe") -Force
Write-Host "[build] bundled verified ClipForge app + Node runtime"

# 3b. Bundle the Playwright headless browser used by the premium HTML/CSS composer.
# Only the headless shell is bundled (~124MB zip / ~287MB on disk): the composer only
# calls page.screenshot(), so no headed browser is needed. At runtime
# wh_local/modules/product_processing/domain/html_composer.py reads
# <install dir>\pw-browsers, so customer machines need no Edge/Chrome and every
# machine renders the same pixels.
$pwBrowsers = Join-Path $dist "pw-browsers"
& $python -c "import playwright" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[build] installing playwright ..."
    & $python -m pip install --disable-pip-version-check "playwright>=1.50,<2"
    if ($LASTEXITCODE -ne 0) { throw "playwright install failed" }
}

# Reuse the shell already downloaded on this machine (local-runtime\pw-browsers is
# gitignored) so repeat builds need no network at all.
$pwCacheRoot = Join-Path $PSScriptRoot "pw-browsers"
$pwCachedShell = $null
if (Test-Path -LiteralPath $pwCacheRoot -PathType Container) {
    $pwCachedShell = Get-ChildItem -LiteralPath $pwCacheRoot -Directory |
        Where-Object { $_.Name -like "chromium_headless_shell-*" } |
        Select-Object -First 1
}
if ($pwCachedShell) {
    Write-Host "[build] reusing cached Playwright headless shell ($($pwCachedShell.Name))"
    New-Item -ItemType Directory -Force -Path $pwBrowsers | Out-Null
    Copy-Item -LiteralPath $pwCachedShell.FullName -Destination $pwBrowsers -Recurse -Force
} else {
    # cdn.playwright.dev is regularly unreachable from CN hosts (the download stalls at
    # 0 bytes), so fetch the exact same Chrome for Testing build from the npmmirror
    # binary mirror first and only fall back to the official installer if that fails.
    $pwRevision = ""
    $pwShellVersion = ""
    try {
        $pwDryRun = (& $python -m playwright install --only-shell --dry-run 2>&1 | Out-String)
        $pwRevision = [regex]::Match($pwDryRun, "chromium-headless-shell v([0-9]+)").Groups[1].Value
        $pwShellVersion = [regex]::Match($pwDryRun, "cft/([0-9.]+)/win64/chrome-headless-shell-win64\.zip").Groups[1].Value
    } catch {
        $pwRevision = ""
        $pwShellVersion = ""
    }
    $pwMirrorDone = $false
    if ($pwRevision -and $pwShellVersion) {
        $pwZipPath = Join-Path $env:TEMP "chrome-headless-shell-win64-$pwShellVersion.zip"
        $pwMirrorUrl = "https://cdn.npmmirror.com/binaries/chrome-for-testing/$pwShellVersion/win64/chrome-headless-shell-win64.zip"
        Write-Host "[build] downloading headless shell $pwShellVersion from mirror ..."
        curl.exe -s -L --max-time 900 -o $pwZipPath $pwMirrorUrl
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $pwZipPath) -and ((Get-Item -LiteralPath $pwZipPath).Length -gt 1MB)) {
            $pwExtractDir = Join-Path $env:TEMP "pw-shell-extract-$PID"
            if (Test-Path -LiteralPath $pwExtractDir) { Remove-Item -LiteralPath $pwExtractDir -Recurse -Force }
            Expand-Archive -LiteralPath $pwZipPath -DestinationPath $pwExtractDir -Force
            $pwPackage = Get-ChildItem -LiteralPath $pwExtractDir -Directory |
                Where-Object { $_.Name -like "chrome-headless-shell-*" } |
                Select-Object -First 1
            if (-not $pwPackage) { throw "unexpected headless shell archive layout in $pwZipPath" }
            # Playwright expects <browsers>\chromium_headless_shell-<revision>\<package>\...
            $pwTarget = Join-Path $pwBrowsers "chromium_headless_shell-$pwRevision"
            if (Test-Path -LiteralPath $pwTarget) { Remove-Item -LiteralPath $pwTarget -Recurse -Force }
            New-Item -ItemType Directory -Force -Path (Join-Path $pwTarget $pwPackage.Name) | Out-Null
            Copy-Item -Path (Join-Path $pwPackage.FullName "*") -Destination (Join-Path $pwTarget $pwPackage.Name) -Recurse -Force
            New-Item -ItemType File -Force -Path (Join-Path $pwTarget "INSTALLATION_COMPLETE") | Out-Null
            Remove-Item -LiteralPath $pwExtractDir -Recurse -Force
            Remove-Item -LiteralPath $pwZipPath -Force
            $pwMirrorDone = $true
            Write-Host "[build] installed headless shell from mirror ($pwShellVersion)"
        }
    }
    if (-not $pwMirrorDone) {
        Write-Host "[build] mirror unavailable, falling back to the Playwright CDN ..."
        $previousPwPath = $env:PLAYWRIGHT_BROWSERS_PATH
        try {
            $env:PLAYWRIGHT_BROWSERS_PATH = $pwBrowsers
            & $python -m playwright install --only-shell
            if ($LASTEXITCODE -ne 0) { throw "playwright browser install failed" }
        } finally {
            $env:PLAYWRIGHT_BROWSERS_PATH = $previousPwPath
        }
    }
}
$pwShell = Get-ChildItem -LiteralPath $pwBrowsers -Directory -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -like "chromium_headless_shell-*" } |
    Select-Object -First 1
if (-not $pwShell) {
    throw "Playwright headless shell was not installed into $pwBrowsers"
}
$pwShellExe = Get-ChildItem -LiteralPath $pwShell.FullName -Recurse -File -Filter "chrome-headless-shell.exe" |
    Select-Object -First 1
if (-not $pwShellExe) {
    throw "Playwright headless shell executable missing under $($pwShell.FullName)"
}
Write-Host "[build] bundled Playwright headless shell ($($pwShell.Name))"

# 4. Copy the app icon so shortcuts can use the product logo (jieye-mark).
# Existing installations keep their app-local credential files because the installer does not
# delete them. Fresh installations must be configured from System Settings or environment vars.
Copy-Item "app-icon.ico" $dist -ErrorAction Stop

# 4b. Compile the offline patch updater into the bundle root (next to MainPG.exe).
# It applies replace/add/delete after the main process exits, then relaunches.
Write-Host "[build] compiling MainPG-Updater.exe ..."
$csc = @(
    "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$env:WINDIR\Microsoft.NET\Framework\v4.0.30319\csc.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $csc) { throw "csc.exe (.NET Framework) not found - cannot build MainPG-Updater.exe" }
& $csc /nologo /target:winexe "/out:$dist\MainPG-Updater.exe" "updater\MainPGUpdater.cs"
if ($LASTEXITCODE -ne 0) { throw "MainPG-Updater.exe compile failed" }
if (-not (Test-Path -LiteralPath "$dist\MainPG-Updater.exe")) { throw "MainPG-Updater.exe missing after compile" }

# 4c. Write version.json (UTF-8 without BOM - Python json.loads rejects BOM).
$versionJson = Join-Path $dist "version.json"
[IO.File]::WriteAllText($versionJson, "{`"version`":`"$Version`"}" + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "[build] wrote $versionJson"

$forbiddenNames = @(
    "cos.local.json",
    "onebound.local.json",
    "temu_gateway.local.json",
    "temu_gateway.enc",
    # 精选专属生图 key：只存在开发者本机，绝不进安装包（2026-12-05）。
    "ai_keys.local.json",
    ".env",
    "workbench.sqlite3"
)
$forbiddenFiles = Get-ChildItem -LiteralPath $dist -Recurse -File | Where-Object {
    $forbiddenNames -contains $_.Name -or
    $_.Extension -in @(".sqlite", ".sqlite3", ".db")
}
if ($forbiddenFiles) {
    throw "Refusing to package local credentials or databases"
}

# The temu template that lands in the package must stay empty. Credentials are
# never bundled at all (see the block further down); filling this file would put
# the shared provider pair into every installer in clear text.
$gatewayTemplate = Join-Path $dist "wh_local\data\temu_gateway.json"
if (Test-Path -LiteralPath $gatewayTemplate) {
    $templateText = [IO.File]::ReadAllText($gatewayTemplate, [Text.Encoding]::UTF8)
    if ($templateText -match '"yl_(client|token)"\s*:\s*"[^"]+"') {
        throw "temu_gateway.json must stay an empty template - Temu credentials are never bundled"
    }
}

# Media publishing: precheck finalization exports final images as public COS
# URLs. Bundle the controlled cos.local.json (as cos.enc) next to the exe so
# installed users can publish final images without manual setup; collection
# credentials (onebound.enc) are bundled the same way. The plaintext files are
# never shipped — they are AES-GCM encrypted into *.enc so a customer cannot
# simply copy the .json and reuse the secret. Keep release credentials outside
# Git by setting MAINPG_COS_CONFIG_PATH and MAINPG_ONEBOUND_CONFIG_PATH (which
# must point at the plaintext source; this script encrypts it on the fly).
# The forbidden-names check above only guards the pre-copy dist state so stale
# credentials from previous builds never leak in silently; .env / databases
# stay forbidden entirely.
$cosSource = if ($env:MAINPG_COS_CONFIG_PATH) {
    $env:MAINPG_COS_CONFIG_PATH
} else {
    Join-Path $PSScriptRoot "wh_local\modules\product_processing\cos.local.json"
}

# 明文缺失时，从上一版产物里复用密文。查找顺序：补丁基线目录、本次备份、dist 下的历史
# 打包目录。1.6.8 曾因新增的「资产校验」失败重跑，dist 被半成品覆盖导致 onebound.enc
# 没被备份、也没被复用，最终安装包缺采集凭据——这里把兜底范围扩大，并在彻底找不到时
# 直接让构建失败，不再只打一行 WARNING。
function Find-ReusableEnc([string]$name) {
    $candidates = @()
    if ($PatchFromDir) { $candidates += (Join-Path $PatchFromDir $name) }
    $candidates += (Join-Path $credBackupDir $name)
    Get-ChildItem -Path (Join-Path $PSScriptRoot "dist") -Directory -Filter "_baseline-*" -ErrorAction SilentlyContinue |
        ForEach-Object { $candidates += (Join-Path $_.FullName $name) }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

if (Test-Path -LiteralPath $cosSource) {
    & $python -m wh_local.secrets encrypt $cosSource (Join-Path $dist "cos.enc") cos
    if ($LASTEXITCODE -ne 0) { throw "encrypting cos credentials failed" }
    Write-Host "[build] bundled cos.enc (media publishing, encrypted)"
} else {
    $reuse = Find-ReusableEnc "cos.enc"
    if (-not $reuse) { throw "cos.enc not available: set MAINPG_COS_CONFIG_PATH to the plaintext cos config" }
    Copy-Item -LiteralPath $reuse -Destination (Join-Path $dist "cos.enc") -Force
    Write-Host "[build] reused cos.enc from $reuse"
}

# OneBound collection credentials: daily-selection / 1688 collection needs the
# project-local API key. A bundle without it silently breaks 1688 collection on
# customer machines, so this is a hard failure.
$oneboundSource = if ($env:MAINPG_ONEBOUND_CONFIG_PATH) {
    $env:MAINPG_ONEBOUND_CONFIG_PATH
} else {
    Join-Path $PSScriptRoot "wh_local\onebound.local.json"
}
if (Test-Path -LiteralPath $oneboundSource) {
    & $python -m wh_local.secrets encrypt $oneboundSource (Join-Path $dist "onebound.enc") onebound
    if ($LASTEXITCODE -ne 0) { throw "encrypting onebound credentials failed" }
    Write-Host "[build] bundled onebound.enc (collection credentials, encrypted)"
} else {
    $reuse = Find-ReusableEnc "onebound.enc"
    if (-not $reuse) { throw "onebound.enc not available: set MAINPG_ONEBOUND_CONFIG_PATH to the plaintext onebound config" }
    Copy-Item -LiteralPath $reuse -Destination (Join-Path $dist "onebound.enc") -Force
    Write-Host "[build] reused onebound.enc from $reuse"
}
foreach ($credName in @("cos.enc", "onebound.enc")) {
    if (-not (Test-Path -LiteralPath (Join-Path $dist $credName))) {
        throw "bundle is missing $credName"
    }
}
Write-Host "[build] verified bundled credentials (cos.enc, onebound.enc)"

# Temu semi-managed listing credentials: NEVER bundle them.
#
# The YL client/token pair is shared by every user. Anything shipped in the
# installer can be extracted (the AES key lives in wh_local/secrets.py and the
# app ships its own decrypt command), so bundling it means one leaked installer
# leaks the credentials for all users - and it cannot be revoked remotely.
#
# The app instead pulls the pair from the customer center after login:
#   GET /api/customer/temu-gateway   (env on the server: WH_TEMU_YL_CLIENT/TOKEN)
# Rotation: the server-side pair is fingerprinted; when it changes, every
# installed client overwrites its local copy within 5 minutes. So rotating on
# the server is the revoke switch - no rebuild, no reinstall.
$temuPlain = Join-Path $PSScriptRoot "wh_local\data\temu_gateway.local.json"
$temuEnc = Join-Path $dist "temu_gateway.enc"
if (Test-Path -LiteralPath $temuEnc -PathType Leaf) {
    Remove-Item -LiteralPath $temuEnc -Force
}
if (Test-Path -LiteralPath $temuPlain -PathType Leaf) {
    throw ("Refusing to build: " + $temuPlain + " exists.`n" +
        "Temu provider credentials must NOT be bundled - a leaked installer would leak them for every user.`n" +
        "Delete or rename that file and rebuild. Installed clients fetch the pair from the customer center after login.")
}
Write-Host "[build] no Temu provider credentials bundled (fetched from the customer center after login)"

# 5. Pack a portable zip (skipped in fast mode; release only publishes the Setup exe)
if ($Fast) {
    Write-Host "[build] fast mode: skipping portable zip"
} else {
    Write-Host "[build] creating portable zip ..."
    $zip = Join-Path $PSScriptRoot "dist\MainPG-portable-$Version.zip"
    if (Test-Path $zip) { Remove-Item $zip }
    Compress-Archive -Path $dist -DestinationPath $zip -CompressionLevel Optimal
}

# 6. Build the Setup installer with Inno Setup (creates desktop / start-menu shortcuts on install)
Write-Host "[build] building Setup installer with Inno Setup ..."
$iscc = @(
    "$env:ProgramFiles(x86)\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "ISCC.exe (Inno Setup 6) not found - install Inno Setup first" }

# mainpg-installer.iss contains Chinese; ISCC decodes BOM-less files using the system ANSI
# code page, so write a UTF-8-with-BOM copy before compiling.
$issSource = Join-Path $PSScriptRoot "mainpg-installer.iss"
$issBuild = Join-Path $PSScriptRoot "mainpg-installer.build.iss"
$issText = Get-Content -Raw -Encoding UTF8 $issSource
[IO.File]::WriteAllText($issBuild, $issText, [Text.UTF8Encoding]::new($true))
try {
    & $iscc "/DMyAppVersion=$Version" "/DMySetupBaseFilename=MainPG-Setup-$Version" $issBuild
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup compile failed" }
} finally {
    Remove-Item $issBuild -ErrorAction SilentlyContinue
}

$installer = Join-Path $PSScriptRoot "dist\MainPG-Setup-$Version.exe"
if (-not (Test-Path -LiteralPath $installer)) { throw "versioned installer output missing: $installer" }

# Keep administrator workflow to one EXE upload: append a ZIP-compatible,
# unsigned patch payload after the Inno installer. The release server verifies
# every file hash and adds the server-only Ed25519 signature before publishing.
if ($autoPatchBaseline) {
    Write-Host "[build] embedding incremental patch payload ..."
    & $python -m wh_local.runtime.embedded_patch_builder `
        --installer $installer `
        --from-dir $autoPatchBaseline `
        --to-dir $dist `
        --from-version $autoPatchFromVersion `
        --to-version $Version
    if ($LASTEXITCODE -ne 0) { throw "embedded patch generation failed" }
    Write-Host "[build] embedded incremental patch: $autoPatchFromVersion -> $Version"
}

# 7. Build the signed incremental patch (optional). Compares PatchFromDir (the
# previous dist\MainPG) against the new bundle and emits only changed files.
if ($PatchFromDir) {
    $signingKeyPath = $env:MAINPG_RELEASE_SIGNING_KEY_PATH
    if (-not $signingKeyPath) {
        throw "MAINPG_RELEASE_SIGNING_KEY_PATH is required when -PatchFromDir requests patch generation"
    }
    if (-not (Test-Path -LiteralPath $signingKeyPath -PathType Leaf)) {
        throw "MAINPG_RELEASE_SIGNING_KEY_PATH does not point to a readable private key file"
    }
    if (-not (Test-Path -LiteralPath $PatchFromDir)) {
        throw "PatchFromDir does not exist: $PatchFromDir"
    }
    if (-not $PatchBaseUrl) {
        throw "PatchBaseUrl is required with -PatchFromDir (e.g. https://workbench.haocoming.top/mainpg/windows/patch/$Version)"
    }
    $patchOut = Join-Path $PSScriptRoot "dist\patch-$Version"
    $oldVersion = "0.0.0"
    $oldVersionJson = Join-Path $PatchFromDir "version.json"
    if (Test-Path -LiteralPath $oldVersionJson) {
        try {
            $oldVersion = (Get-Content -Raw -LiteralPath $oldVersionJson | ConvertFrom-Json).version
        } catch { }
    }
    & $python -m wh_local.runtime.patch_manifest_builder `
        --from-dir $PatchFromDir `
        --to-dir $dist `
        --from-version $oldVersion `
        --to-version $Version `
        --file-base-url $PatchBaseUrl `
        --private-key-path $signingKeyPath `
        --output-dir $patchOut
    if ($LASTEXITCODE -ne 0) { throw "patch manifest generation failed" }
    if (-not (Test-Path -LiteralPath (Join-Path $patchOut "patch-manifest.json"))) { throw "patch manifest output missing" }
    Write-Host "[build] signed incremental patch: $patchOut"
}

if ($InstallerUrl) {
    $signingKeyPath = $env:MAINPG_RELEASE_SIGNING_KEY_PATH
    if (-not $signingKeyPath) {
        throw "MAINPG_RELEASE_SIGNING_KEY_PATH is required when -InstallerUrl requests release-manifest generation"
    }
    if (-not (Test-Path -LiteralPath $signingKeyPath -PathType Leaf)) {
        throw "MAINPG_RELEASE_SIGNING_KEY_PATH does not point to a readable private key file"
    }

    $sha256 = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    $manifest = Join-Path $PSScriptRoot "dist\release-manifest.json"
    & $python -m wh_local.runtime.release_manifest `
        --version $Version `
        --mandatory $Mandatory.IsPresent.ToString().ToLowerInvariant() `
        --installer-url $InstallerUrl `
        --sha256 $sha256 `
        --release-notes $ReleaseNotes `
        --published-at $PublishedAt `
        --private-key-path $signingKeyPath `
        --output $manifest
    if ($LASTEXITCODE -ne 0) { throw "release-manifest signing failed" }
    if (-not (Test-Path -LiteralPath $manifest)) { throw "release manifest output missing: $manifest" }
    Write-Host "[build] signed release manifest: $manifest"
}

Write-Host "[build] done: $zip"
Write-Host "[build] done: $installer"
if ($autoPatchBaseline -and (Test-Path -LiteralPath $autoPatchBaseline)) {
    Remove-Item -LiteralPath $autoPatchBaseline -Recurse -Force
}
if ($credBackupDir -and (Test-Path -LiteralPath $credBackupDir)) {
    Remove-Item -LiteralPath $credBackupDir -Recurse -Force
}
