# The portable ThirdHand.exe on a "USB drive": open a setlist from it, pull the drive out, go on playing.
# Run after build-exe.ps1. Needs Python, port 8767 free and, for the virtual disk, an administrator.
# Everything Third Hand writes goes into a temporary folder.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$work = Join-Path $env:TEMP ('stagerig-portable-' + [guid]::NewGuid().ToString('N'))
$letter = 'STUVWXYZ'.ToCharArray() | Where-Object { -not (Test-Path "${_}:\") } | Select-Object -First 1
if (-not $letter) { throw 'No free drive letter.' }
$stick = "${letter}:"
$disk = "$work\stick.vhd"
$base = 'http://127.0.0.1:8767'
$virtual = $false
$plugged = $false
$app = $null

function DiskPart([string[]]$lines) {
    Set-Content -Encoding ascii -LiteralPath "$work\diskpart.txt" -Value $lines
    $text = & diskpart.exe /s "$work\diskpart.txt"
    if ($LASTEXITCODE) { throw "diskpart failed: $($text -join ' ')" }
}

function Gone {
    foreach ($i in 1..20) {
        if (-not (Test-Path "$stick\")) { return $true }
        Start-Sleep -Milliseconds 250
    }
    return $false
}

function Pull {
    if ($virtual) {
        # Each way takes the drive away under the running program. Windows on a build machine refuses some of them.
        $ways = @(
            { DiskPart "select vdisk file=`"$disk`"", 'detach vdisk' },
            { Dismount-DiskImage -ImagePath $disk -ErrorAction Stop | Out-Null },
            { & mountvol.exe $stick /p; if ($LASTEXITCODE) { throw 'mountvol failed.' } }
        )
        foreach ($way in $ways) {
            try { & $way } catch { Write-Warning "The drive stayed: $_" }
            if (Gone) { break }
        }
    } else {
        & subst.exe $stick /d
        if ($LASTEXITCODE) { throw "Could not remove $stick." }
    }
    $script:plugged = $false
}

function Fetch([string]$path, [string]$file) {
    Invoke-WebRequest "$base$path" -OutFile $file -UseBasicParsing -TimeoutSec 20
}

New-Item -ItemType Directory -Path "$work\stick", "$work\home" -Force | Out-Null
try {
    try {
        DiskPart "create vdisk file=`"$disk`" maximum=300 type=expandable", "select vdisk file=`"$disk`"",
            'attach vdisk', 'create partition primary', 'format fs=fat32 quick label=STICK', "assign letter=$letter"
        if (-not (Test-Path "$stick\")) { throw "The virtual disk did not appear as $stick." }
        $virtual = $true
    } catch {
        Write-Warning "No virtual disk: $_"
        try { DiskPart "select vdisk file=`"$disk`"", 'detach vdisk' } catch { }  # half made
        Write-Warning 'Using subst instead. This shows that Third Hand needs no file on the drive after it has started.'
        Write-Warning 'It does not show what Windows does when a drive disappears under a running program.'
        & subst.exe $stick "$work\stick"
        if ($LASTEXITCODE) { throw 'subst failed too.' }
    }
    $plugged = $true

    Copy-Item -LiteralPath "$root\dist\ThirdHand.exe" -Destination "$stick\"
    $made = & python "$root\tests\portability_check.py" --setlist "$stick\Third Hand Setlists\Stick"
    if ($LASTEXITCODE) { throw 'Could not write the test setlist.' }
    $song = $made | ConvertFrom-Json

    # Only Third Hand gets the temporary home. The tools this script runs later keep the real one.
    $real = $env:LOCALAPPDATA, $env:APPDATA, $env:USERPROFILE
    $env:LOCALAPPDATA = "$work\home\local"
    $env:APPDATA = "$work\home\roaming"
    $env:USERPROFILE = "$work\home"
    $env:STAGERIG_DRIVES = "$stick\"
    $app = Start-Process -FilePath "$stick\ThirdHand.exe" -ArgumentList '--background', '--no-uac', '--port', '8767' -PassThru
    $env:LOCALAPPDATA, $env:APPDATA, $env:USERPROFILE = $real
    foreach ($i in 1..60) { try { Invoke-RestMethod "$base/api/health" -TimeoutSec 5 | Out-Null; break } catch { Start-Sleep -Milliseconds 500 } }

    $open = @{ do = 'open' }
    $reply = Invoke-RestMethod "$base/api/songs" -Method Post -ContentType application/json -Body ($open | ConvertTo-Json) -TimeoutSec 20
    if ($reply.places) {
        $open.found = $reply.places.found[0].id
        Invoke-RestMethod "$base/api/songs" -Method Post -ContentType application/json -Body ($open | ConvertTo-Json) -TimeoutSec 20 | Out-Null
    }
    $wav = "/api/songs/file?r=$($song.version)&as=wav"
    $copied = $false
    foreach ($i in 1..60) {
        try { Fetch $wav "$work\before.wav"; $copied = $true; break } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $copied) { throw 'The song did not arrive from the drive.' }
    if ((Get-FileHash "$work\before.wav").Hash -ne $song.sha256) { throw 'The copied song differs.' }

    Pull
    if (Test-Path "$stick\") { throw "$stick is still there." }

    # Pages, chart, sheets and the recording, none of which may need the drive.
    foreach ($path in '/', '/band', '/connect', '/song.js', '/song.css', '/api/health', '/api/state', '/api/songs',
        "/api/songs/chart?r=$($song.version)", "/api/songs/file?r=$($song.version)&as=text",
        "/api/songs/file?r=$($song.version)&as=chordpro", '/api/songs/places', $wav) {
        Fetch $path "$work\after.bin"
    }
    if ((Get-FileHash "$work\after.bin").Hash -ne $song.sha256) { throw 'The song differs after the drive was pulled out.' }
    if ($app.HasExited) { throw 'Third Hand stopped when the drive was pulled out.' }
    $how = if ($virtual) { 'a virtual disk' } else { 'a subst drive' }
    Write-Output "Portable Third Hand went on after $how was removed."
} finally {
    if ($app -and -not $app.HasExited) {
        try { Invoke-RestMethod "$base/api/local/shutdown" -Method Post -ContentType application/json -Body '{}' -TimeoutSec 10 | Out-Null } catch { }
        if (-not $app.WaitForExit(10000)) { & taskkill.exe /T /F /PID $app.Id | Out-Null }
    }
    if ($plugged) { try { Pull } catch { Write-Warning $_ } }
    Start-Sleep 2
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}
