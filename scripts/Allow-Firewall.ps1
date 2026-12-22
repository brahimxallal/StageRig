$rule = 'StageRig-HTTP-8765'
$cmd = "/c netsh advfirewall firewall delete rule name=""$rule"" >nul 2>&1 & netsh advfirewall firewall add rule name=""$rule"" dir=in action=allow protocol=TCP localport=8765 remoteip=localsubnet profile=any"
Start-Process -FilePath 'cmd.exe' -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList $cmd
& python (Join-Path (Split-Path -Parent $PSScriptRoot) 'setup.py') --doctor