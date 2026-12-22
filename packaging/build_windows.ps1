param(
    [string]$Version = "1.4.1",
    [switch]$SkipInstaller,
    [switch]$BuildMsix
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

Write-Host "==> Generating packaging\speedforge.ico..." -ForegroundColor Cyan
python -c "from pathlib import Path; from speedforge_desktop.tray import create_tray_icon_image; img = create_tray_icon_image(256); img.save(Path('packaging/speedforge.ico'), format='ICO', sizes=[(256,256),(128,128),(64,64),(32,32),(16,16)])"
if ($LASTEXITCODE -ne 0) { throw "Failed to generate speedforge.ico" }

Write-Host "==> Building SpeedForge PyInstaller bundle..." -ForegroundColor Cyan
python -m PyInstaller --noconfirm --clean packaging\dual_dl.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

Write-Host "==> Building SpeedForge Companion PyInstaller bundle..." -ForegroundColor Cyan
python -m PyInstaller --noconfirm --clean packaging\companion.spec
if ($LASTEXITCODE -ne 0) { throw "Companion PyInstaller build failed" }

$ExePath = Join-Path $Root "dist\SpeedForge\SpeedForge.exe"
$GuiExePath = Join-Path $Root "dist\SpeedForge\SpeedForgeGUI.exe"
$CompanionExePath = Join-Path $Root "dist\SpeedForgeCompanion\SpeedForgeCompanion.exe"
if (-not (Test-Path $ExePath)) { throw "Expected executable missing: $ExePath" }
if (-not (Test-Path $GuiExePath)) { throw "Expected GUI executable missing: $GuiExePath" }
if (-not (Test-Path $CompanionExePath)) { throw "Expected Companion executable missing: $CompanionExePath" }

Write-Host "==> Running executable smoke checks..." -ForegroundColor Cyan
& $ExePath --version
if ($LASTEXITCODE -ne 0) { throw "--version check failed" }
& $ExePath --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "--help check failed" }
& $ExePath --list-interfaces
if ($LASTEXITCODE -ne 0) { throw "--list-interfaces check failed" }
& $CompanionExePath --version
if ($LASTEXITCODE -ne 0) { throw "Companion --version check failed" }

Write-Host "==> Packaging Portable ZIPs & Browser Extension ZIPs..." -ForegroundColor Cyan
$PortableZip = Join-Path $Root "dist\SpeedForge-Portable-$Version-win64.zip"
if (Test-Path $PortableZip) { Remove-Item $PortableZip -Force }
Compress-Archive -Path (Join-Path $Root "dist\SpeedForge\*") -DestinationPath $PortableZip -CompressionLevel Optimal

$CompanionZip = Join-Path $Root "dist\SpeedForgeCompanion-Portable-$Version-win64.zip"
if (Test-Path $CompanionZip) { Remove-Item $CompanionZip -Force }
Compress-Archive -Path (Join-Path $Root "dist\SpeedForgeCompanion\*") -DestinationPath $CompanionZip -CompressionLevel Optimal

python packaging\build_extensions.py --version "$Version"
if ($LASTEXITCODE -ne 0) { throw "Failed to validate/build browser extension ZIPs" }

if (-not $SkipInstaller) {
    $isccCmd = Get-Command "iscc.exe" -ErrorAction SilentlyContinue
    $isccExe = $null
    if ($isccCmd) {
        $isccExe = $isccCmd.Source
    } else {
        $defaultIscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
        if (Test-Path $defaultIscc) { $isccExe = $defaultIscc }
    }
    if ($isccExe) {
        Write-Host "==> Compiling Inno Setup installers via $isccExe..." -ForegroundColor Cyan
        & $isccExe "/DMyAppVersion=$Version" (Join-Path $Root "packaging\installer.iss")
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup full installer compilation failed" }
        & $isccExe "/DMyAppVersion=$Version" (Join-Path $Root "packaging\companion.iss")
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup companion installer compilation failed" }
        $LatestCompExe = Join-Path $Root "dist\SpeedForgeCompanion-Setup-win64.exe"
        $VerCompExe = Join-Path $Root "dist\SpeedForgeCompanion-Setup-$Version-win64.exe"
        if (Test-Path $LatestCompExe) {
            Copy-Item $LatestCompExe $VerCompExe -Force
        }
    } else {
        Write-Warning "Inno Setup (iscc.exe) not found; skipping installer compilation."
    }
}

Write-Host "==> Generating SHA256SUMS.txt..." -ForegroundColor Cyan
$Artifacts = Get-ChildItem (Join-Path $Root "dist") -File | Where-Object {
    $_.Name -match '\.(exe|zip)$'
}
$SumLines = @()
foreach ($item in $Artifacts) {
    $hash = (Get-FileHash -Path $item.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumLines += "$hash  $($item.Name)"
    Set-Content -Path ($item.FullName + ".sha256") -Value "$hash  $($item.Name)" -Encoding ASCII
}
$SumLines | Set-Content -Path (Join-Path $Root "dist\SHA256SUMS.txt") -Encoding ASCII

$NotesLines = @(
    "## SpeedForge v$Version",
    "",
    "Combine Wi-Fi + 5G USB tethering speeds natively on Windows without a VPN or external proxy.",
    "",
    "### SHA-256 Checksums",
    "``````"
) + $SumLines + @("``````")
$NotesLines | Set-Content -Path (Join-Path $Root "dist\RELEASE_NOTES.md") -Encoding UTF8
if ($BuildMsix) {
    Write-Host "==> Building opt-in MSIX package..." -ForegroundColor Cyan
    & (Join-Path $PSScriptRoot "build_msix.ps1") -Version $Version -SourceDir (Join-Path $Root "dist\SpeedForge")
    if ($LASTEXITCODE -ne 0) { throw "MSIX packaging failed" }
}
Write-Host "==> Build complete! Artifacts written to dist\" -ForegroundColor Green
