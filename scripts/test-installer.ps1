# Run after build-exe.ps1. Pass the original v1.0.0 portable as -LegacyExe to test migration.
# Quit Third Hand first. Setup stops any copy that is running, and this test starts its own on port 8765.
# That copy installs AbletonOSC in your User Library, as Third Hand always does.
param(
    [string]$LegacyExe,
    [string]$Iscc
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$payload = Get-Item -LiteralPath "$root\dist\ThirdHand.exe"
$version = $payload.VersionInfo.FileVersion
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'Build ThirdHand.exe before testing the installer.' }
if (-not $Iscc) {
    $Iscc = "$root\tools\inno\ISCC.exe"
    if (-not (Test-Path -LiteralPath $Iscc)) { $Iscc = (Get-Command ISCC.exe).Source }
}
if ($LegacyExe -and (Get-FileHash -LiteralPath $LegacyExe).Hash -ne 'dd96f77988fb4f66427175a7c3f65214893a9dfedc28713cae7f9ccb18fd1105') {
    throw 'Use the official v1.0.0 ThirdHand.exe as the legacy fixture.'
}

function Invoke-IsolatedSetup([string]$Installer, [string]$Target, [int]$ExpectedExit = 0) {
    $flags = @('/SP-', '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', ('/DIR="{0}"' -f $Target))
    $proc = Start-Process -WindowStyle Hidden -FilePath $Installer -ArgumentList $flags -PassThru -Wait
    if ($proc.ExitCode -ne $ExpectedExit) { throw "Setup returned $($proc.ExitCode), expected $ExpectedExit." }
}

$test = Join-Path $root ("_build\setup-test-" + [guid]::NewGuid().ToString('N'))
$app = Join-Path $test 'test install'
$src = Join-Path $test 'test download'
New-Item -ItemType Directory -Path "$test\dist","$test\scripts",$src,$app -Force | Out-Null
try {
    Copy-Item -LiteralPath $payload.FullName -Destination "$test\dist"
    Copy-Item -LiteralPath "$root\stagerig.ico","$root\LICENSE","$root\THIRD-PARTY-NOTICES.txt" -Destination $test
    # Keep installation and migration logic, but disable profile registration, shortcuts and startup.
    $iss = Get-Content -Raw -LiteralPath "$PSScriptRoot\ThirdHand.iss"
    $iss = $iss.Replace('UsePreviousAppDir=yes', "UsePreviousAppDir=no`nUninstallable=no`nCreateUninstallRegKey=no")
    $iss = $iss.Replace('DefaultDirName={code:Place}', 'DefaultDirName={src}\fallback')
    # Never touch the real Desktop, Downloads or program folder.
    $iss = $iss.Replace("'{localappdata}\Programs\", "'{src}\apps\")
    $iss = $iss.Replace("'{userdesktop}'", "'{src}\desktop'").Replace("'{%USERPROFILE}\Downloads'", "'{src}\downloads'")
    $iss = $iss.Replace("'{userdesktop}\", "'{src}\desktop\").Replace("'{userprograms}\", "'{src}\programs\")
    $iss = $iss -replace '(?s)\[Icons\].*?\[Code\]', '[Code]'
    if ($iss -match '\[(Icons|Run|Registry)\]|\{localappdata\}|\{userdesktop\}|\{userprograms\}|USERPROFILE' -or $iss -notmatch 'Uninstallable=no') {
        throw 'Installer template changed. Check isolation before testing.'
    }
    $script = "$test\scripts\ThirdHand.iss"
    $iss | Set-Content -Encoding ascii -LiteralPath $script
    & $Iscc /Q "/DAppVersion=$version" "/O$src" $script
    if ($LASTEXITCODE) { throw 'Installer compilation failed.' }
    $setup = "$src\ThirdHand-Setup.exe"
    if ($LegacyExe) {
        Copy-Item -LiteralPath $LegacyExe -Destination "$src\StageRig.exe"
        Set-Content -Encoding ascii -LiteralPath "$src\rig_data.json" -Value '{"combos":[{"name":"old"}]}'
    }
    Invoke-IsolatedSetup $setup $app
    if ($LegacyExe) {
        if (-not (Test-Path -LiteralPath "$src\StageRig.exe.bak") -or
            (Get-FileHash -LiteralPath "$app\rig_data.json").Hash -ne (Get-FileHash -LiteralPath "$src\rig_data.json").Hash) {
            throw 'The portable app or its profile was not migrated.'
        }
        Copy-Item -LiteralPath $LegacyExe -Destination "$app\StageRig.exe" -Force
    }
    if ($LegacyExe) {
        # A copy in another usual place moves too, and its rig arrives when none is installed.
        New-Item -ItemType Directory -Path "$src\desktop" | Out-Null
        Copy-Item -LiteralPath $LegacyExe -Destination "$src\desktop\StageRig.exe"
        Set-Content -Encoding ascii -LiteralPath "$src\desktop\rig_data.json" -Value '{"combos":[{"name":"desktop"}]}'
        Remove-Item -LiteralPath "$app\rig_data.json"
        Invoke-IsolatedSetup $setup $app
        if (-not (Test-Path -LiteralPath "$src\desktop\StageRig.exe.bak") -or
            (Get-Content -Raw -LiteralPath "$app\rig_data.json") -notmatch 'desktop') {
            throw 'StageRig 1 on the Desktop was not migrated.'
        }
    }
    # A first install starts with the rig and the phones of a portable copy, and leaves that copy alone.
    New-Item -ItemType Directory -Path "$src\downloads\runtime" -Force | Out-Null
    Copy-Item -LiteralPath $payload.FullName -Destination "$src\downloads"
    Set-Content -Encoding ascii -LiteralPath "$src\downloads\rig_data.json" -Value '{"combos":[{"name":"portable"}]}'
    Set-Content -Encoding ascii -LiteralPath "$src\downloads\runtime\pairing.json" -Value '{}'
    if (Test-Path -LiteralPath "$app\rig_data.json") { Remove-Item -LiteralPath "$app\rig_data.json" }
    Invoke-IsolatedSetup $setup $app
    if ((Get-Content -Raw -LiteralPath "$app\rig_data.json") -notmatch 'portable' -or
        -not (Test-Path -LiteralPath "$app\runtime\pairing.json") -or
        -not (Test-Path -LiteralPath "$src\downloads\ThirdHand.exe") -or
        -not (Test-Path -LiteralPath "$src\downloads\rig_data.json")) {
        throw 'The rig of the portable copy did not come along, or the copy was changed.'
    }
    Remove-Item -Recurse -LiteralPath "$app\runtime"
    Set-Content -Encoding ascii -LiteralPath "$app\rig_data.json" -Value '{"songs":[{"name":"saved"}]}'
    Set-Content -Encoding ascii -LiteralPath "$src\StageRig.exe" -Value 'unrelated executable'
    $profileHash = (Get-FileHash -LiteralPath "$app\rig_data.json").Hash
    $unrelatedHash = (Get-FileHash -LiteralPath "$src\StageRig.exe").Hash
    Invoke-IsolatedSetup $setup $app
    # Until version 2.0 this was called StageRig. That copy gets the new name, and nothing of the old one stays.
    New-Item -ItemType Directory -Path "$src\desktop","$src\programs" -Force | Out-Null
    Move-Item -LiteralPath "$app\ThirdHand.exe" -Destination "$app\StageRig.exe"
    $oldLinks = "$src\desktop\StageRig.lnk", "$src\programs\StageRig.lnk", "$src\programs\StageRig demo.lnk"
    $oldLinks | ForEach-Object { Set-Content -LiteralPath $_ -Value 'x' }
    Invoke-IsolatedSetup $setup $app
    if (-not (Test-Path -LiteralPath "$app\ThirdHand.exe")) { throw 'StageRig 2 did not become Third Hand.' }
    foreach ($old in $oldLinks + "$app\StageRig.exe") { if (Test-Path -LiteralPath $old) { throw "Setup left $old" } }
    # Upgrade a copy that is running in the background.
    $running = Start-Process -FilePath "$app\ThirdHand.exe" -ArgumentList '--background','--no-uac' -PassThru
    $health = $null
    foreach ($attempt in 1..60) {
        try { $health = Invoke-RestMethod 'http://127.0.0.1:8765/api/health' -TimeoutSec 10; break } catch { Start-Sleep -Milliseconds 500 }
    }
    if ($health.version -ne $version) { throw 'The installed Third Hand did not start.' }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    Invoke-IsolatedSetup $setup $app
    if (-not $running.WaitForExit(1000)) { throw 'Setup left the old Third Hand running.' }
    if ($timer.Elapsed.TotalSeconds -gt 25) { throw "Upgrading a running Third Hand took $($timer.Elapsed.TotalSeconds) seconds." }
    Write-Output "Upgraded a running copy in $([int]$timer.Elapsed.TotalSeconds) seconds."
    & $Iscc /Q /DAppVersion=0.0.1 /FOlder-Setup $script
    if ($LASTEXITCODE) { throw 'Downgrade fixture compilation failed.' }
    Invoke-IsolatedSetup "$test\dist\Older-Setup.exe" $app 7
    if ((Get-FileHash -LiteralPath "$app\ThirdHand.exe").Hash -ne (Get-FileHash -LiteralPath $payload.FullName).Hash -or
        (Get-FileHash -LiteralPath "$app\rig_data.json").Hash -ne $profileHash -or
        (Get-FileHash -LiteralPath "$src\StageRig.exe").Hash -ne $unrelatedHash) {
        throw 'Setup changed a profile, unrelated EXE, or installed version unexpectedly.'
    }
    Write-Output "Installer checks passed for $version (legacy migration tested: $([bool]$LegacyExe))."
} finally {
    if ($running -and -not $running.HasExited) { Stop-Process -Id $running.Id -Force; Start-Sleep 2 }
    $resolved = (Resolve-Path -LiteralPath $test).Path
    if ((Split-Path -Parent $resolved) -eq (Join-Path $root '_build')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
