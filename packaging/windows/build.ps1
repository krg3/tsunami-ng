# Build the Tsunami NG installer for Windows:
#
#   powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1 [-Remote DIR] [-Build N] [-Python 3.14]
#
# Needs Rust with Visual Studio's C++ build tools, Python, GnuPG for Windows (for gpgv.exe)
# and Inno Setup 6 or 7. Remote is a folder with the signed Linux programs uploaded to servers
# (tsunami, tsunamid, MANIFEST, MANIFEST.sig: make -f Makefile.tui sign on Linux); Build is the
# build number, by default the count of git commits. Python packages go into a virtual
# environment under build\windows. The installer lands in dist\windows\installer.
param(
    [string]$Remote = "",
    [string]$Build = "",
    [string]$Python = "3.14"
)
$ErrorActionPreference = "Stop"
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
Set-Location $root
$work = Join-Path $root "build\windows"
$stage = Join-Path $work "stage"
$dist = Join-Path $root "dist\windows"
if (-not $Remote) { $Remote = Join-Path $root "remote" }
$version = (Get-Content (Join-Path $root "packaging\VERSION") -Raw).Trim()
if (-not $Build) { $Build = (git -C $root rev-list --count HEAD).Trim() }

function Run($program, [string[]]$arguments) {
    & $program @arguments
    if ($LASTEXITCODE -ne 0) { throw "$program failed with exit code $LASTEXITCODE" }
}

function Find($what, [string[]]$candidates) {
    foreach ($pattern in $candidates) {
        $found = Get-ChildItem $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { return $found.FullName }
    }
    throw "Could not find $what (looked for $($candidates -join ', '))"
}

Write-Host "== Tsunami NG $version build $Build"
$gpgv = Find "gpgv.exe (install GnuPG for Windows)" @("$env:ProgramFiles\GnuPG\bin\gpgv.exe", "${env:ProgramFiles(x86)}\GnuPG\bin\gpgv.exe")
$iscc = Find "ISCC.exe (install Inno Setup)" @("$env:ProgramFiles\Inno Setup *\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup *\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup *\ISCC.exe")

Write-Host "== Python packages"
$venv = Join-Path $work "venv"
$py = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $py)) { Run "py" @("-$Python", "-m", "venv", $venv) }
Run $py @("-m", "pip", "install", "--quiet", "--upgrade", "pip")
Run $py @("-m", "pip", "install", "--quiet", "pyinstaller", "paramiko", "PySide6", "pillow")

Write-Host "== Transfer programs"
# Rust needs Visual Studio's linker. It finds the versions of Visual Studio it knows; for a
# newer one, take the environment of its developer prompt (vcvars64.bat).
if (-not (Get-Command link.exe -ErrorAction SilentlyContinue)) {
    $vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
    $vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if (-not $vs) { throw "Install Visual Studio (or its Build Tools) with the C++ workload" }
    $vcvars = Join-Path $vs "VC\Auxiliary\Build\vcvars64.bat"
    cmd /c "`"$vcvars`" >nul && set" | ForEach-Object {
        if ($_ -match '^([^=]+)=(.*)$') { Set-Item "env:$($Matches[1])" $Matches[2] }
    }
}
Run "cargo" @("build", "--release", "--locked", "--manifest-path", "engine\Cargo.toml")

Write-Host "== Stage"
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force "$stage\bin", "$stage\remote", "$stage\gpg" | Out-Null
Copy-Item "engine\target\release\tsunami.exe", "engine\target\release\tsunamid.exe" "$stage\bin"
foreach ($name in "tsunami", "tsunamid", "MANIFEST", "MANIFEST.sig") { Copy-Item (Join-Path $Remote $name) "$stage\remote" }
$gnupg = Split-Path $gpgv
Copy-Item $gpgv "$stage\gpg"
# Only the DLLs gpgv loads, and theirs in turn (GnuPG's folder has others, such as SQLite for
# gpg's key database), found with Visual Studio's dumpbin; without it, every DLL there.
$dumpbin = Get-Command dumpbin.exe -ErrorAction SilentlyContinue
if ($dumpbin) {
    $needed = @{}
    $todo = @($gpgv)
    while ($todo.Count -gt 0) {
        $file, $todo = $todo[0], @($todo | Select-Object -Skip 1)
        foreach ($line in & $dumpbin.Source /nologo /dependents $file) {
            $dll = $line.Trim()
            if ($dll -match '\.dll$' -and -not $needed[$dll] -and (Test-Path (Join-Path $gnupg $dll))) {
                $needed[$dll] = $true
                $todo += (Join-Path $gnupg $dll)
            }
        }
    }
    foreach ($dll in $needed.Keys) { Copy-Item (Join-Path $gnupg $dll) "$stage\gpg" }
    Write-Host "gpgv needs $($needed.Keys -join ', ')"
} else {
    Copy-Item "$gnupg\*.dll" "$stage\gpg"
}
Run $py @("-c", "from PIL import Image; Image.open(r'icons\tsunami-ng.png').save(r'$stage\tsunami-ng.ico', sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])")

Write-Host "== Signature of the Linux programs"
# With the staged gpgv alone, and no other GnuPG on the PATH to lend it a DLL left out.
$path = $env:PATH
$env:PATH = "$stage\gpg;$env:SystemRoot\System32;$env:SystemRoot"
Run $py @("-I", "tsunami_release.py", "check", "$stage\remote")
$env:PATH = $path

Write-Host "== PyInstaller"
$env:TSUNAMI_NG_STAGE = $stage
Run $py @("-m", "PyInstaller", "--noconfirm", "--distpath", $dist, "--workpath", (Join-Path $work "pyinstaller"), "packaging\windows\tsunami-ng.spec")
$app = Join-Path $dist "Tsunami NG\Tsunami NG.exe"

Write-Host "== Smoke test"
$shown = (& $app --version | Out-String).Trim()
Write-Host $shown
if ($shown -notmatch "build") { throw "Tsunami NG.exe --version did not answer: $shown" }
$resolved = (& $app --tsunami-ng-ssh ssh -G -- someone@example.com | Out-String)
if ($resolved -notmatch "hostname example.com") { throw "The SSH stand-in did not answer: $resolved" }

Write-Host "== Installer"
Run $iscc @("/Q", "/DVersion=$version", "/DBuild=$Build", "/DSource=$dist\Tsunami NG", "/DIcon=$stage\tsunami-ng.ico", "/DOutput=$dist\installer", "packaging\windows\tsunami-ng.iss")
Get-ChildItem "$dist\installer\*.exe" | ForEach-Object { Write-Host "Built $($_.FullName)" }
