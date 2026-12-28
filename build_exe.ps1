$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$distDir = Join-Path $root "dist\ScheduledPy"
$iconPath = Join-Path $root "assets\ScheduledPy.ico"
$backupDir = Join-Path $env:TEMP ("ScheduledPy-build-backup-" + [guid]::NewGuid().ToString())
$backupDb = Join-Path $backupDir "scheduled_py.sqlite3"
$stageRoot = Join-Path $env:TEMP ("ScheduledPy-build-stage-" + [guid]::NewGuid().ToString())
$stageDistRoot = Join-Path $stageRoot "dist"
$stageAppDir = Join-Path $stageDistRoot "ScheduledPy"

# 选择装有 PyInstaller 的解释器：PATH 上的默认 python 可能是没装该库的新版本。
$pythonExe = "python"
try {
    $candidate = & py -3.11 -c "import PyInstaller, sys; print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path "$candidate".Trim())) {
        $pythonExe = "$candidate".Trim()
    }
} catch {
    # py 启动器不可用或 3.11 未安装 PyInstaller 时，保留默认 python
}

function Invoke-RobocopyChecked {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination
    )

    robocopy $Source $Destination /E /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -gt 7) {
        throw "robocopy failed with exit code $LASTEXITCODE while copying $Source to $Destination"
    }
    $global:LASTEXITCODE = 0
}

function Remove-DirectoryRobust {
    param(
        [Parameter(Mandatory = $true)][string]$Path
    )

    if (-not (Test-Path $Path)) {
        return
    }

    $resolvedPath = [System.IO.Path]::GetFullPath($Path)
    $resolvedTemp = [System.IO.Path]::GetFullPath($env:TEMP)
    if (-not $resolvedPath.StartsWith($resolvedTemp, [System.StringComparison]::OrdinalIgnoreCase) -and
        -not $resolvedPath.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to remove unexpected directory: $resolvedPath"
    }

    $emptyDir = Join-Path $env:TEMP ("ScheduledPy-empty-" + [guid]::NewGuid().ToString())
    New-Item -ItemType Directory -Force -Path $emptyDir | Out-Null
    try {
        robocopy $emptyDir $Path /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -gt 7) {
            throw "robocopy cleanup failed with exit code $LASTEXITCODE for $Path"
        }
        $global:LASTEXITCODE = 0
        Remove-Item -LiteralPath $Path -Force
    }
    finally {
        if (Test-Path $emptyDir) {
            Remove-Item -LiteralPath $emptyDir -Force
        }
    }
}

Push-Location $root
try {
    if (-not (Test-Path $iconPath)) {
        & $pythonExe tools\generate_icon.py
    }

    if (Test-Path $distDir) {
        New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
        $dbPath = Join-Path $distDir "scheduled_py.sqlite3"
        if (Test-Path $dbPath) {
            Copy-Item -Force -Path $dbPath -Destination $backupDb
        }
    }

    & $pythonExe -m PyInstaller `
        --noconfirm `
        --clean `
        --onedir `
        --windowed `
        --name ScheduledPy `
        --distpath $stageDistRoot `
        --icon $iconPath `
        scheduled_py_launcher.py

    New-Item -ItemType Directory -Force -Path $distDir | Out-Null

    $targetInternal = Join-Path $distDir "_internal"
    if (Test-Path $targetInternal) {
        Remove-DirectoryRobust -Path $targetInternal
    }
    Invoke-RobocopyChecked -Source (Join-Path $stageAppDir "_internal") -Destination $targetInternal

    Copy-Item -Force -Path (Join-Path $stageAppDir "ScheduledPy.exe") -Destination (Join-Path $distDir "ScheduledPy.exe")

    New-Item -ItemType Directory -Force -Path (Join-Path $distDir "jobs") | Out-Null
    if (Test-Path $backupDb) {
        Copy-Item -Force -Path $backupDb -Destination (Join-Path $distDir "scheduled_py.sqlite3")
    }

    Copy-Item -Force -Path (Join-Path $root "README.md") -Destination (Join-Path $distDir "README.md")

    $examplesSource = Join-Path $root "examples"
    $examplesTarget = Join-Path $distDir "examples"
    if (Test-Path $examplesTarget) {
        Remove-Item -LiteralPath $examplesTarget -Recurse -Force
    }
    Copy-Item -Recurse -Force -Path $examplesSource -Destination $examplesTarget

    Write-Host "Built: $distDir\ScheduledPy.exe"
}
finally {
    if (Test-Path $backupDir) {
        Remove-DirectoryRobust -Path $backupDir
    }
    if (Test-Path $stageRoot) {
        Remove-DirectoryRobust -Path $stageRoot
    }
    Pop-Location
}
