$ErrorActionPreference = 'Continue'
$root = Split-Path -Parent $PSScriptRoot
$dist = Join-Path $root 'dist'
$bld  = Join-Path $root '_build'
$osc  = Join-Path $root 'bundled\AbletonOSC'
$py   = (Get-Command python).Source

& $py (Join-Path $root 'setup.py') --install
if (-not (Test-Path "$osc\__init__.py")) {
  $srcOsc = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'Ableton\User Library\Remote Scripts\AbletonOSC'
  New-Item -ItemType Directory -Path (Split-Path -Parent $osc) -Force | Out-Null
  Copy-Item $srcOsc -Destination $osc -Recurse -Force
  Get-ChildItem $osc -Directory -Filter '__pycache__' -Recurse -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force
}
if (Test-Path $bld) { Remove-Item $bld -Recurse -Force }
New-Item -ItemType Directory -Path $bld, $dist -Force | Out-Null

$piArgs = @(
  '-m','PyInstaller','--noconfirm','--clean','--onefile','--noconsole',
  '--name','StageRig','--icon',"$root\stagerig.ico",'--paths',$root,
  '--hidden-import','server','--hidden-import','qr_svg',
  '--distpath',$dist,'--workpath',"$bld\work",'--specpath',$bld,
  '--add-data',"$root\ui.html;.",'--add-data',"$root\connect.html;.",
  '--add-data',"$root\fonts;fonts",'--add-data',"$osc;bundled\AbletonOSC",
  "$root\stagerig_app.py"
)
$bp = Start-Process -FilePath $py -ArgumentList $piArgs -NoNewWindow -Wait -PassThru
if ($bp.ExitCode -eq 0) {
  Remove-Item $bld -Recurse -Force -ErrorAction SilentlyContinue
  Write-Output "Built: $dist\StageRig.exe"
} else {
  Write-Output "PyInstaller failed (exit $($bp.ExitCode))"
}