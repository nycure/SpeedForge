param(
    [string]$Version = "1.4.1",
    [string]$SourceDir = "",
    [string]$ExpectedZipSha256 = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$MsixDir = Join-Path $Root "packaging\msix"
$DistDir = Join-Path $Root "dist"
$StagingDir = Join-Path $Root "build\msix_staging"
$ExtractDir = Join-Path $Root "build\msix_extract"
$OutMsix = Join-Path $DistDir "SpeedForge-$Version.msix"

New-Item -ItemType Directory -Force -Path $DistDir | Out-Null

# 1. Generate Store PNG logo assets
Write-Host "==> Generating MSIX PNG logo assets..."
python (Join-Path $MsixDir "generate_assets.py")
if ($LASTEXITCODE -ne 0) { throw "Asset generation failed" }

# 2. Locate makeappx.exe from Windows 10/11 SDK
$MakeAppx = (Get-Command makeappx.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $MakeAppx) {
    $MakeAppx = Get-ChildItem "C:\Program Files (x86)\Windows Kits\10\bin" -Filter makeappx.exe -Recurse -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -match '\\x64\\makeappx\.exe$' } |
        Sort-Object FullName -Descending |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $MakeAppx) { throw "makeappx.exe not found. Install Windows 10/11 SDK." }
Write-Host "==> Using makeappx: $MakeAppx"

# 3. Clean staging directory
if (Test-Path $StagingDir) { Remove-Item -Recurse -Force $StagingDir }
New-Item -ItemType Directory -Force -Path $StagingDir | Out-Null

# 4. Populate staging folder from either -SourceDir or official GitHub Release Portable ZIP
if ($SourceDir) {
    Write-Host "==> Copying files from $SourceDir..."
    Copy-Item -Path (Join-Path $SourceDir "*") -Destination $StagingDir -Recurse -Force
} else {
    $ZipName = "SpeedForge-Portable-$Version-win64.zip"
    $ZipPath = Join-Path $DistDir $ZipName
    if (-not (Test-Path $ZipPath)) {
        $ZipUrl = "https://github.com/nycure/SpeedForge/releases/download/v$Version/$ZipName"
        Write-Host "==> Downloading $ZipUrl..."
        Invoke-WebRequest -Uri $ZipUrl -OutFile $ZipPath -UseBasicParsing
    }
    if (-not $ExpectedZipSha256) {
        $SumsUrl = "https://github.com/nycure/SpeedForge/releases/download/v$Version/SHA256SUMS.txt"
        $SumsPath = Join-Path $DistDir "SHA256SUMS-$Version.txt"
        try {
            Write-Host "==> Downloading $SumsUrl..."
            Invoke-WebRequest -Uri $SumsUrl -OutFile $SumsPath -UseBasicParsing
            $MatchLine = Get-Content -Path $SumsPath | Where-Object { $_ -match ([regex]::Escape($ZipName) + '$') } | Select-Object -First 1
            if ($MatchLine -and $MatchLine -match '^([a-fA-F0-9]{64})\s+') {
                $ExpectedZipSha256 = $Matches[1].ToLowerInvariant()
            } else {
                throw "Could not find SHA-256 entry for $ZipName in $SumsUrl. Pass -ExpectedZipSha256 explicitly."
            }
        } finally {
            if (Test-Path $SumsPath) { Remove-Item -Force -ErrorAction SilentlyContinue $SumsPath }
        }
    }
    $ActualHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedZipSha256.ToLowerInvariant()) {
        throw "SHA-256 mismatch for $ZipName. Expected $ExpectedZipSha256, got $ActualHash"
    }
    Write-Host "==> Verified SHA-256 for $ZipName"
    if (Test-Path $ExtractDir) { Remove-Item -Recurse -Force $ExtractDir }
    New-Item -ItemType Directory -Force -Path $ExtractDir | Out-Null
    Write-Host "==> Extracting $ZipName..."
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force

    # Flatten single top-level folder (e.g. SpeedForge/) if present
    $TopEntries = Get-ChildItem -Path $ExtractDir
    if ($TopEntries.Count -eq 1 -and $TopEntries[0].PSIsContainer) {
        Copy-Item -Path (Join-Path $TopEntries[0].FullName "*") -Destination $StagingDir -Recurse -Force
    } else {
        Copy-Item -Path (Join-Path $ExtractDir "*") -Destination $StagingDir -Recurse -Force
    }
}

if (-not (Test-Path (Join-Path $StagingDir "SpeedForgeGUI.exe"))) {
    throw "SpeedForgeGUI.exe not found at root of staging dir: $StagingDir"
}
if (-not (Test-Path (Join-Path $StagingDir "SpeedForge.exe"))) {
    throw "SpeedForge.exe not found at root of staging dir (required for AppExecutionAlias): $StagingDir"
}

# 5. Copy AppxManifest.xml (stamped to Version="X.Y.Z.0") and Assets/
$ManifestSrc = Join-Path $MsixDir "AppxManifest.xml"
$ManifestDst = Join-Path $StagingDir "AppxManifest.xml"
$ManifestXml = Get-Content -Path $ManifestSrc -Raw -Encoding UTF8
$MsixVer = if ($Version -match '^\d+\.\d+\.\d+$') { "$Version.0" } else { $Version }
$ManifestXml = $ManifestXml -replace '(\s)Version="\d+\.\d+\.\d+\.\d+"', "`$1Version=""$MsixVer"""
[System.IO.File]::WriteAllText($ManifestDst, $ManifestXml, (New-Object System.Text.UTF8Encoding($false)))

$AssetsDst = Join-Path $StagingDir "Assets"
New-Item -ItemType Directory -Force -Path $AssetsDst | Out-Null
Copy-Item -Path (Join-Path $MsixDir "Assets\*") -Destination $AssetsDst -Force

# 6. Pack unsigned MSIX (Microsoft Store signs it automatically during certification)
if (Test-Path $OutMsix) { Remove-Item -Force $OutMsix }
Write-Host "==> Packing $OutMsix..."
& $MakeAppx pack /o /d $StagingDir /p $OutMsix
if ($LASTEXITCODE -ne 0) { throw "makeappx pack failed with exit code $LASTEXITCODE" }

$MsixHash = (Get-FileHash -Path $OutMsix -Algorithm SHA256).Hash
$MsixSizeMb = [math]::Round((Get-Item $OutMsix).Length / 1MB, 2)
Write-Host "==> Built: $OutMsix ($MsixSizeMb MB)"
Write-Host "==> SHA-256: $MsixHash"
