param([string]$OutputDir = "", [string]$BuildRoot = "")
$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $OutputDir) { $OutputDir = Join-Path $Root 'release' }
$AutoBuildRoot = -not $BuildRoot
if ($AutoBuildRoot) {
    $BuildRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('jingyuan-build-' + [guid]::NewGuid().ToString('N'))
}
$OutputDir = [System.IO.Path]::GetFullPath($OutputDir)
$BuildRoot = [System.IO.Path]::GetFullPath($BuildRoot)
$PrevUvEnv = $env:UV_PROJECT_ENVIRONMENT
$PrevFrontDist = $env:JINGYUAN_FRONTEND_DIST

Push-Location $Root
try {
    $Version = (Get-Content -Raw -Encoding UTF8 -LiteralPath 'fronted/package.json' | ConvertFrom-Json).version
    $ZipName = "JingYuan-$Version-win-x64-portable.zip"
    $SetupName = "JingYuan-Setup-$Version.exe"
    $Zip = Join-Path $OutputDir $ZipName
    $Setup = Join-Path $OutputDir $SetupName
    foreach ($artifact in @($Zip, $Setup)) {
        if (Test-Path -LiteralPath $artifact) { throw "Release file already exists: $artifact" }
    }

    $Iscc = $null
    $isccCmd = Get-Command 'ISCC.exe' -ErrorAction SilentlyContinue
    if ($isccCmd) {
        $Iscc = $isccCmd.Source
    } else {
        foreach ($cand in @(
            (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
            'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
            'C:\Program Files\Inno Setup 6\ISCC.exe'
        )) {
            if ($cand -and (Test-Path -LiteralPath $cand)) {
                $Iscc = $cand
                break
            }
        }
    }
    if (-not $Iscc) {
        throw "Inno Setup 6 (ISCC.exe) not found. Install Inno Setup 6 to build $SetupName."
    }

    New-Item -ItemType Directory -Force -Path $OutputDir, $BuildRoot | Out-Null
    if (-not $env:UV_PROJECT_ENVIRONMENT) { $env:UV_PROJECT_ENVIRONMENT = Join-Path $BuildRoot 'venv' }

    pnpm --dir fronted install --frozen-lockfile --ignore-scripts
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    pnpm --dir fronted typecheck
    if ($LASTEXITCODE) { exit $LASTEXITCODE }

    $env:JINGYUAN_FRONTEND_DIST = Join-Path $BuildRoot 'web'
    pnpm --dir fronted build --outDir $env:JINGYUAN_FRONTEND_DIST
    if ($LASTEXITCODE) { exit $LASTEXITCODE }

    $PythonDist = Join-Path $BuildRoot 'python'
    uv run --project backend --locked --extra packaging --python 3.13 pyinstaller backend/packaging/finresearch.spec --noconfirm --distpath $PythonDist --workpath (Join-Path $BuildRoot 'pyinstaller')
    if ($LASTEXITCODE) { exit $LASTEXITCODE }

    $AppDir = Join-Path $PythonDist 'JingYuan'
    uv run --project backend --locked --python 3.13 python scripts/smoke_sidecar.py (Join-Path $AppDir 'JingYuan.exe')
    if ($LASTEXITCODE) { exit $LASTEXITCODE }

    # 1. 标准 Windows 安装包（不含 .portable，数据存于 %APPDATA%\FinResearch）
    $IssFile = Join-Path $Root 'backend\packaging\installer.iss'
    & $Iscc "/DAppVersion=$Version" "/DSourceDir=$AppDir" "/DOutputDir=$OutputDir" $IssFile
    if ($LASTEXITCODE) { exit $LASTEXITCODE }
    if (-not (Test-Path -LiteralPath $Setup)) { throw "Expected installer not created: $Setup" }
    Write-Output $SetupName

    # 2. 免安装绿色便携压缩包（含 .portable，数据存于同级 portable-data\）
    New-Item -ItemType File -Force -Path (Join-Path $AppDir '.portable') | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory($AppDir, $Zip, [System.IO.Compression.CompressionLevel]::Optimal, $true)
    Write-Output $ZipName
} finally {
    $env:UV_PROJECT_ENVIRONMENT = $PrevUvEnv
    $env:JINGYUAN_FRONTEND_DIST = $PrevFrontDist
    Pop-Location
    if ($AutoBuildRoot -and (Test-Path -LiteralPath $BuildRoot)) {
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue -LiteralPath $BuildRoot
    }
}
