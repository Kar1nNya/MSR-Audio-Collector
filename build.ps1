#Requires -Version 5.1
<#
.SYNOPSIS
    Build a portable Windows x64 executable of MSR Audio Collector.

.DESCRIPTION
    Runs the offline test suite, bundles msr.py with PyInstaller (onedir,
    console mode), embeds version/author resources, prepares a ready-to-run
    portable directory in dist/ and creates a versioned zip archive. Onedir
    avoids one-file extraction on every launch so the terminal splash appears
    promptly. The executable keeps its writable data beside itself:
    dist/data, dist/downloads and dist/data/settings.json. The build is not
    code-signed.

.PARAMETER Python
    Python interpreter to use. Defaults to "python"; it must be Windows x64
    Python 3.14 with requirements-build.txt installed.

.PARAMETER SkipTests
    Skip the unittest run before packaging. The executable smoke checks still run.

.PARAMETER InstallDependencies
    Run "python -m pip install -r requirements-build.txt" before building.

.PARAMETER NoZip
    Do not create the versioned release zip archive.
#>
[CmdletBinding()]
param(
    [string]$Python = "python",
    [switch]$SkipTests,
    [switch]$InstallDependencies,
    [switch]$NoZip
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $ProjectRoot

if ($env:OS -ne "Windows_NT") {
    throw "build.ps1 builds the Windows x64 executable and must be run on Windows."
}

$AppName = "MSR-Audio-Collector"
$BuildRequirements = Join-Path $ProjectRoot "requirements-build.txt"

if ($InstallDependencies) {
    & $Python -m pip install -r $BuildRequirements
    if ($LASTEXITCODE -ne 0) { throw "Installing build dependencies failed (exit $LASTEXITCODE)." }
}

& $Python -c "import PyInstaller, requests, prompt_toolkit, wcwidth, mutagen" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "Missing runtime/build dependencies. Run: $Python -m pip install -r requirements-build.txt"
}

$Version = (& $Python -c "import msr; print(msr.APP_VERSION)").Trim()
if ($LASTEXITCODE -ne 0 -or $Version -notmatch '^[0-9A-Za-z._-]+$') {
    throw "Could not read APP_VERSION from msr.py."
}

if (-not $SkipTests) {
    Write-Host "[build] Running the offline test suite..."
    & $Python -X utf8 -m unittest discover -s tests
    if ($LASTEXITCODE -ne 0) { throw "Tests failed (exit $LASTEXITCODE); executable was not built." }
}

$BuildRoot = Join-Path $ProjectRoot "build\pyinstaller"
$WorkDir = Join-Path $BuildRoot "work"
$SpecDir = Join-Path $BuildRoot "spec"
$StageDist = Join-Path $BuildRoot "dist"
$DistDir = Join-Path $ProjectRoot "dist"
$StageAppDir = Join-Path $StageDist $AppName
$StageExe = Join-Path $StageAppDir "$AppName.exe"
$StageInternal = Join-Path $StageAppDir "_internal"
$ExePath = Join-Path $DistDir "$AppName.exe"
$InternalDir = Join-Path $DistDir "_internal"
$DataDir = Join-Path $DistDir "data"
$IndexDest = Join-Path $DataDir "index.json"
$ReadmeDest = Join-Path $DistDir "README.md"
$LicenseDest = Join-Path $DistDir "LICENSE"
$ZipPath = Join-Path $DistDir "$AppName-v$Version-windows-x64.zip"

# Only clean known generated locations. Never recursively remove dist/data,
# which may contain the portable build's downloads and saved settings.
if (Test-Path -LiteralPath $BuildRoot) {
    Remove-Item -LiteralPath $BuildRoot -Recurse -Force
}
New-Item -ItemType Directory -Path $WorkDir, $SpecDir, $StageDist -Force | Out-Null

# Embed Windows version resources (visible in Explorer -> Properties -> Details).
# This is unsigned publisher metadata, not an Authenticode signature.
$VersionNumbers = @()
foreach ($part in ($Version -split '[.\-+]')) {
    if ($part -match '^\d+$' -and [int]$part -le 65535) { $VersionNumbers += [int]$part } else { $VersionNumbers += 0 }
}
while ($VersionNumbers.Count -lt 4) { $VersionNumbers += 0 }
$FileVersion = $VersionNumbers[0..3] -join '.'
$FixedVersion = $VersionNumbers[0..3] -join ', '
$VersionInfoPath = Join-Path $BuildRoot "version_info.txt"
$VersionInfo = @"
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=($FixedVersion),
    prodvers=($FixedVersion),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
    ),
  kids=[
    StringFileInfo(
      [
      StringTable(
        '040904B0',
        [StringStruct('CompanyName', 'Karinnn'),
        StringStruct('FileDescription', 'MSR Audio Collector - Unofficial Monster Siren Records WAV downloader'),
        StringStruct('FileVersion', '$FileVersion'),
        StringStruct('InternalName', 'MSR-Audio-Collector'),
        StringStruct('LegalCopyright', 'Copyright (c) 2026 Karinnn. Unofficial fan project; not affiliated with Hypergryph.'),
        StringStruct('OriginalFilename', 'MSR-Audio-Collector.exe'),
        StringStruct('ProductName', 'MSR Audio Collector'),
        StringStruct('ProductVersion', '$Version'),
        StringStruct('Comments', 'Unofficial fan-made collector. Music copyright belongs to Hypergryph and the respective artists.')])
      ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@
Set-Content -LiteralPath $VersionInfoPath -Value $VersionInfo -Encoding ASCII

Write-Host "[build] Packaging $AppName v$Version with PyInstaller..."
& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --console `
    --name $AppName `
    --distpath $StageDist `
    --workpath $WorkDir `
    --specpath $SpecDir `
    --version-file $VersionInfoPath `
    --log-level WARN `
    msr.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed (exit $LASTEXITCODE)." }
if (-not (Test-Path -LiteralPath $StageExe -PathType Leaf)) {
    throw "PyInstaller did not produce $StageExe."
}

New-Item -ItemType Directory -Path $DistDir, $DataDir -Force | Out-Null
foreach ($generated in @($ExePath, $ZipPath)) {
    if (Test-Path -LiteralPath $generated) { Remove-Item -LiteralPath $generated -Force }
}
if (Test-Path -LiteralPath $InternalDir) { Remove-Item -LiteralPath $InternalDir -Recurse -Force }
Copy-Item -LiteralPath $StageExe -Destination $ExePath -Force
Copy-Item -LiteralPath $StageInternal -Destination $InternalDir -Recurse -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot "data\index.json") -Destination $IndexDest -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot "README.md") -Destination $ReadmeDest -Force
Copy-Item -LiteralPath (Join-Path $ProjectRoot "LICENSE") -Destination $LicenseDest -Force

# Smoke checks use the real frozen executable from its final location.
& $ExePath --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Built executable failed the --help smoke check." }
& $ExePath list -s "Falling Down" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Built executable could not read dist/data/index.json." }
$ExeVersionInfo = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($ExePath)
if ($ExeVersionInfo.CompanyName -ne "Karinnn" -or $ExeVersionInfo.FileVersion -ne $FileVersion) {
    throw "Built executable is missing its embedded version/author metadata."
}
Write-Host ("[build] Version metadata: CompanyName={0}; FileVersion={1}" -f `
    $ExeVersionInfo.CompanyName, $ExeVersionInfo.FileVersion)

if (-not $NoZip) {
    # Windows PowerShell 5.1 needs the base assembly loaded explicitly before
    # ZipArchiveMode / ZipFileExtensions can be resolved.
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::Open($ZipPath, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        $level = [System.IO.Compression.CompressionLevel]::Optimal
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $ExePath, "$AppName.exe", $level) | Out-Null
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $IndexDest, "data/index.json", $level) | Out-Null
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $ReadmeDest, "README.md", $level) | Out-Null
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $LicenseDest, "LICENSE", $level) | Out-Null
        Get-ChildItem -LiteralPath $InternalDir -Recurse -File | ForEach-Object {
            $entryName = "_internal/" + $_.FullName.Substring($InternalDir.Length + 1).Replace('\', '/')
            [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $_.FullName, $entryName, $level) | Out-Null
        }
    }
    finally {
        $zip.Dispose()
    }
    Write-Host "[build] Release archive: $ZipPath"
}

$ExeInfo = Get-Item -LiteralPath $ExePath
Write-Host ("[build] Executable: {0} ({1:N0} bytes)" -f $ExePath, $ExeInfo.Length)
Write-Host "[build] Runtime directory: $InternalDir"
Write-Host "[build] Portable data: $DataDir"
Write-Host "[build] Done."
