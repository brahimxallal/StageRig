# Run after build-exe.ps1. Pass the original v1.0.0 portable as -LegacyExe to test migration.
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
    Copy-Item -LiteralPath "$root\stagerig.ico" -Destination $test
    # Keep installation and migration logic, but disable profile registration, shortcuts and startup.
    $iss = Get-Content -Raw -LiteralPath "$PSScriptRoot\StageRig.iss"
    $iss = $iss.Replace('UsePreviousAppDir=yes', "UsePreviousAppDir=no`nUninstallable=no`nCreateUninstallRegKey=no")
    $iss = $iss.Replace('DefaultDirName={localappdata}\Programs\StageRig', 'DefaultDirName={src}\fallback')
    $iss = $iss -replace '(?s)\[Icons\].*?\[Code\]', '[Code]'
    if ($iss -match '\[(Icons|Run|Registry)\]|\{localappdata\}' -or $iss -notmatch 'Uninstallable=no') {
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
    Set-Content -Encoding ascii -LiteralPath "$app\rig_data.json" -Value '{"songs":[{"name":"saved"}]}'
    Set-Content -Encoding ascii -LiteralPath "$src\StageRig.exe" -Value 'unrelated executable'
    $profileHash = (Get-FileHash -LiteralPath "$app\rig_data.json").Hash
    $unrelatedHash = (Get-FileHash -LiteralPath "$src\StageRig.exe").Hash
    Invoke-IsolatedSetup $setup $app
    Invoke-IsolatedSetup $setup $app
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
    $resolved = (Resolve-Path -LiteralPath $test).Path
    if ((Split-Path -Parent $resolved) -eq (Join-Path $root '_build')) {
        Remove-Item -LiteralPath $resolved -Recurse -Force
    }
}
