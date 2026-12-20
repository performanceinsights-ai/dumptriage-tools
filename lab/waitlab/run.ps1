# Signs C:\lab\waitlab.sys, registers it and starts it. Its threads take their waits, and 15 s later it bugchecks 0xE2.
$ErrorActionPreference = 'Stop'
$cert = Get-ChildItem Cert:\LocalMachine\My -CodeSigningCert | Where-Object Subject -eq 'CN=waitlab lab'
Set-AuthenticodeSignature C:\lab\waitlab.sys $cert | Select-Object -ExpandProperty Status
Copy-Item C:\lab\waitlab.sys C:\Windows\System32\drivers\waitlab.sys -Force
sc.exe create waitlab type= kernel start= demand binPath= System32\drivers\waitlab.sys
sc.exe start waitlab
