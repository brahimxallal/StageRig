param(
    [switch]$PortableOnly,
    [string]$Iscc
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $root 'dist'
$python = Join-Path $root 'tools\build-env\Scripts\python.exe'
$stage = Join-Path $root ("_build\" + [guid]::NewGuid().ToString('N'))

if (-not $PortableOnly) {
    if (-not $Iscc) {
        $Iscc = @(
            "$root\tools\inno\ISCC.exe"
            "$env:LOCALAPPDATA\Programs\Inno Setup 7\ISCC.exe"
            "$env:ProgramFiles\Inno Setup 7\ISCC.exe"
            "${env:ProgramFiles(x86)}\Inno Setup 7\ISCC.exe"
            (Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source
        ) | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
    }
    if (-not $Iscc) { throw 'Install Inno Setup 7, specify -Iscc <path to ISCC.exe> or use -PortableOnly.' }
}

if (-not (Test-Path -LiteralPath $python)) {
    & py -3.12 -m venv "$root\tools\build-env"
    if ($LASTEXITCODE) { throw 'Python 3.12 x64 is required.' }
}
& $python -c "import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32)"
if ($LASTEXITCODE) { throw 'Use Python 3.12 x64 in tools\build-env.' }
& $python -m pip install --disable-pip-version-check --quiet 'pyinstaller==6.22.3' 'cryptography==51.0.1' 'cffi==2.1.1' 'pycparser==3.12'
if ($LASTEXITCODE) { throw 'Could not prepare PyInstaller and the package for the camera.' }
& $python -m pip install --disable-pip-version-check --quiet -r "$PSScriptRoot\wifi-packages.txt"
if ($LASTEXITCODE) { throw 'Could not prepare the packages for the Wi-Fi of this PC.' }

$source = Get-Content -Raw -LiteralPath "$root\server.py"
if ($source -notmatch '(?m)^VERSION\s*=\s*["''](\d+\.\d+\.\d+)["'']') { throw 'Expected VERSION in server.py.' }
$version = $Matches[1]
# An installed Third Hand finds this in Setup's properties and installs only the release it was told about.
if ($source -notmatch '(?m)^RELEASE\s*=\s*VERSION(\s*\+\s*"( beta \d+)")?\s*$') { throw 'Expected RELEASE in server.py.' }
$release = $version + $Matches[2]
$tuple = $version.Replace('.', ',') + ',0'
New-Item -ItemType Directory -Path $stage, $dist -Force | Out-Null
try {
    & $python "$root\osc_bundle.py" "$stage\AbletonOSC"
    if ($LASTEXITCODE) { throw 'Could not prepare verified AbletonOSC bundle.' }

    @"
VSVersionInfo(ffi=FixedFileInfo(filevers=($tuple), prodvers=($tuple)), kids=[
    StringFileInfo([StringTable('040904B0', [
        StringStruct('ProductName', 'Third Hand'), StringStruct('FileDescription', 'Third Hand'),
        StringStruct('ProductVersion', '$version'), StringStruct('FileVersion', '$version'),
        StringStruct('OriginalFilename', 'ThirdHand.exe')
    ])]), VarFileInfo([VarStruct('Translation', [1033, 1200])])
])
"@ | Set-Content -Encoding ascii -LiteralPath "$stage\version.txt"

    $piArgs = @(
        '-m','PyInstaller','--noconfirm','--clean','--onefile','--noconsole',
        '--name','ThirdHand','--icon',"$root\stagerig.ico",'--version-file',"$stage\version.txt",
        '--paths',$root,'--distpath',$dist,'--workpath',"$stage\work",'--specpath',$stage,
        '--add-data',"$root\ui.html;.",'--add-data',"$root\connect.html;.",
        '--add-data',"$root\band.html;.",'--add-data',"$root\awake.js;.",'--add-data',"$root\pair.html;.",'--add-data',"$root\fonts\fonts.css;fonts",
        '--add-data',"$root\fonts\*.woff2;fonts",
        '--add-data',"$root\camera.html;.",'--add-data',"$root\camera_setup.html;.",'--add-data',"$root\camera.js;.",
        '--add-data',"$root\scripts\studio_audio.py;scripts",
        '--add-data',"$root\scripts\cover_maker.py;scripts",'--add-data',"$root\scripts\cover_plan.py;scripts",'--add-data',"$root\scripts\cover_card.py;scripts",'--add-data',"$root\scripts\mastering.py;scripts",
        '--add-data',"$root\scripts\song_audio.py;scripts",'--add-data',"$root\scripts\song_chords.py;scripts",'--add-data',"$root\scripts\studio_daemon.py;scripts",
        '--add-data',"$root\studio_device.py;.",'--add-data',"$root\song.py;.",'--add-data',"$root\chords.py;.",'--add-data',"$root\song.js;.",'--add-data',"$root\song.css;.",
        '--add-data',"$root\THIRD-PARTY-NOTICES.txt;.",'--add-data',"$root\LICENSE;.",
        '--add-data',"$stage\AbletonOSC;bundled\AbletonOSC",
        "$root\stagerig_app.py"
    )
    & $python @piArgs
    if ($LASTEXITCODE) { throw 'PyInstaller failed.' }
    # Before Setup is built, so the installed and the portable EXE are the same file.
    & $python "$PSScriptRoot\mark_exe.py" "$dist\ThirdHand.exe"
    if ($LASTEXITCODE) { throw 'Could not mark ThirdHand.exe for USB drives.' }
    Write-Output "Built $dist\ThirdHand.exe ($version)"

    if (-not $PortableOnly) {
        & $Iscc /Qp "/DAppVersion=$version" "/DAppRelease=$release" "$PSScriptRoot\ThirdHand.iss"
        if ($LASTEXITCODE) { throw 'Inno Setup failed.' }
        Write-Output "Built $dist\ThirdHand-Setup.exe ($version)"
    }
} finally {
    $resolved = (Resolve-Path -LiteralPath $stage).Path
    if ((Split-Path -Parent $resolved) -eq (Join-Path $root '_build')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
