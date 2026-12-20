# One-time VM setup (stock Windows Server 2025, Secure Boot off): test signing, a kernel memory dump on bugcheck, kd
# from the Windows SDK, and the code-signing certificate. Reboot before run.ps1: test signing takes effect at boot,
# and until then the driver does not load.
$ErrorActionPreference = 'Stop'
bcdedit /set testsigning on | Out-Null
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl' -Name CrashDumpEnabled -Value 2  # kernel memory dump
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\CrashControl' -Name AutoReboot -Value 1
$exe = 'C:\winsdksetup.exe'
Invoke-WebRequest 'https://go.microsoft.com/fwlink/?linkid=2376217' -OutFile $exe -UseBasicParsing
$sig = Get-AuthenticodeSignature $exe
if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') { throw 'unsigned installer' }
Start-Process $exe -ArgumentList '/features OptionId.WindowsDesktopDebuggers /quiet /norestart /ceip off' -Wait
$cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=waitlab lab' -CertStoreLocation Cert:\LocalMachine\My
foreach ($store in 'Root', 'TrustedPublisher') {
  $s = New-Object System.Security.Cryptography.X509Certificates.X509Store($store, 'LocalMachine'); $s.Open('ReadWrite'); $s.Add($cert); $s.Close()
}
New-Item -ItemType Directory -Force C:\lab | Out-Null
"setup done; kd: $((Get-Item 'C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\kd.exe').VersionInfo.FileVersion)"
