$ErrorActionPreference = 'Continue'
$adb = (Get-Command adb -ErrorAction SilentlyContinue).Source
if (-not $adb) { Write-Output 'adb not found. Use Android USB Tethering instead.'; return }
$devs = (& $adb devices 2>&1 | Select-String '\tdevice$')
if (-not $devs) { Write-Output 'No Android USB-debugging device found.'; return }
foreach ($line in $devs) {
  $s = ($line.ToString() -split '\s+')[0]
  & $adb -s $s reverse tcp:8765 tcp:8765 | Out-Null
  & $adb -s $s shell am start -a android.intent.action.VIEW -d "http://127.0.0.1:8765" 2>&1 | Out-Null
  Write-Output "USB tunnel active on $s -> http://127.0.0.1:8765"
}