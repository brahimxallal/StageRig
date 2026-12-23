# Run after build-exe.ps1. Pass the original v1.0.0 portable as -LegacyExe to test migration.
# Quit StageRig first. Setup stops any copy that is running, and this test starts its own on port 8765.
# That copy installs AbletonOSC in your User Library, as StageRig always does.
param(
    [string]$LegacyExe,
    [string]$Iscc
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$payload = Get-Item -LiteralPath "$root\dist\StageRig.exe"
$version = $payload.VersionInfo.FileVersion
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'Build StageRig.exe before testing the installer.' }
if (-not $Iscc) {
    $Iscc = "$root\tools\inno\ISCC.exe"
    if (-not (Test-Path -LiteralPath $Iscc)) { $Iscc = (Get-Command ISCC.exe).Source }
}
if ($LegacyExe -and (Get-FileHash -LiteralPath $LegacyExe).Hash -ne 'dd96f77988fb4f66427175a7c3f65214893a9dfedc28713cae7f9ccb18fd1105') {
    throw 'Use the official v1.0.0 StageRig.exe as the legacy fixture.'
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
    $iss = Get-Content -Raw -LiteralPath "$PSScriptRoot\StageRig.iss"
    $iss = $iss.Replace('UsePreviousAppDir=yes', "UsePreviousAppDir=no`nUninstallable=no`nCreateUninstallRegKey=no")
    $iss = $iss.Replace('DefaultDirName={localappdata}\Programs\StageRig', 'DefaultDirName={src}\fallback')
    # Never touch the real Desktop or Downloads folder.
    $iss = $iss.Replace("'{userdesktop}'", "'{src}\desktop'").Replace("'{%USERPROFILE}\Downloads'", "'{src}\downloads'")
    $iss = $iss -replace '(?s)\[Icons\].*?\[Code\]', '[Code]'
    if ($iss -match '\[(Icons|Run|Registry)\]|\{localappdata\}|\{userdesktop\}|USERPROFILE' -or $iss -notmatch 'Uninstallable=no') {
        throw 'Installer template changed. Check isolation before testing.'
    }
    $script = "$test\scripts\StageRig.iss"
    $iss | Set-Content -Encoding ascii -LiteralPath $script
    & $Iscc /Q "/DAppVersion=$version" "/O$src" $script
    if ($LASTEXITCODE) { throw 'Installer compilation failed.' }
    $setup = "$src\StageRig-Setup.exe"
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
    Set-Content -Encoding ascii -LiteralPath "$app\rig_data.json" -Value '{"songs":[{"name":"saved"}]}'
    Set-Content -Encoding ascii -LiteralPath "$src\StageRig.exe" -Value 'unrelated executable'
    $profileHash = (Get-FileHash -LiteralPath "$app\rig_data.json").Hash
    $unrelatedHash = (Get-FileHash -LiteralPath "$src\StageRig.exe").Hash
    Invoke-IsolatedSetup $setup $app
    # Upgrade a copy that is running in the background.
    $running = Start-Process -FilePath "$app\StageRig.exe" -ArgumentList '--background','--no-uac' -PassThru
    $health = $null
    foreach ($attempt in 1..60) {
        try { $health = Invoke-RestMethod 'http://127.0.0.1:8765/api/health' -TimeoutSec 10; break } catch { Start-Sleep -Milliseconds 500 }
    }
    if ($health.version -ne $version) { throw 'The installed StageRig did not start.' }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    Invoke-IsolatedSetup $setup $app
    if (-not $running.WaitForExit(1000)) { throw 'Setup left the old StageRig running.' }
    if ($timer.Elapsed.TotalSeconds -gt 25) { throw "Upgrading a running StageRig took $($timer.Elapsed.TotalSeconds) seconds." }
    Write-Output "Upgraded a running copy in $([int]$timer.Elapsed.TotalSeconds) seconds."
    & $Iscc /Q /DAppVersion=0.0.1 /FOlder-Setup $script
    if ($LASTEXITCODE) { throw 'Downgrade fixture compilation failed.' }
    Invoke-IsolatedSetup "$test\dist\Older-Setup.exe" $app 7
    if ((Get-FileHash -LiteralPath "$app\StageRig.exe").Hash -ne (Get-FileHash -LiteralPath $payload.FullName).Hash -or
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
