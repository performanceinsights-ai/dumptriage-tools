# waitlab

A small test driver that makes a kernel memory dump with threads waiting on an ERESOURCE, a guarded mutex and a wait
on any of several objects (WaitAny). Its system threads take those waits, then it bugchecks 0xE2 (arguments `0x4239`,
`0x4234`) 15 seconds after it loads.

It is the driver behind the DumpTriage post [The deadlock that wasn't, and what symbols and source
add](https://performanceinsights.ai/blog/the-deadlock-that-wasnt/). **It crashes the machine on purpose**: run it only
on a throwaway VM.

| Thread | Holds | Waits on |
|---|---|---|
| H | mutant M1, ERESOURCE R1 (exclusive), guarded mutex G | mutant M2 (`KeWaitForSingleObject`) |
| E | mutant M2 | any of M1 and event EV (`KeWaitForMultipleObjects`, WaitAny); EV is never set |
| B | | R1, exclusive |
| C | | R1, shared |
| D | | G (`KeAcquireGuardedMutex`) |
| S1, S2 | R2, shared | a notification event that is never set |
| X | | R2, exclusive |

E is the root of every chain through H (R1, G, M2); R2's chain ends at its shared owners.

## Files

- `waitlab.c`: the driver, 76 lines of C. It declares the few ntoskrnl exports it calls.
- `ntoskrnl.def`: the import library list for those exports.
- `build.sh`: builds `waitlab.sys` and `waitlab.pdb` on Linux with clang and lld, no WDK.
- `setup.ps1`: one-time VM setup (test signing, kernel memory dumps, kd, a self-signed code-signing certificate).
- `run.ps1`: signs `C:\lab\waitlab.sys`, registers it as a kernel driver and starts it.

## Build

On Ubuntu (or any distro with LLVM 18):

```sh
sudo apt install clang-18 lld-18 llvm-18
./build.sh
```

This writes `waitlab.sys` and `waitlab.pdb` in this directory. The PDB carries line info with the source path
`C:\src\waitlab\waitlab.c`. A rebuild is not byte for byte the same (the image is stamped with the build time), so
keep the `.sys` and `.pdb` from one build together if you want the symbols to match a dump.

## Run

On a throwaway Windows VM with Secure Boot off, from an elevated PowerShell in a copy of this directory:

```powershell
./setup.ps1
Restart-Computer
```

After the reboot:

```powershell
./run.ps1
```

The VM bugchecks after about 15 seconds and comes back with a kernel memory dump at `C:\Windows\MEMORY.DMP`. You can
open it in WinDbg (kd) with or without `waitlab.pdb` on the symbol path.

To do the same by hand: enable test signing (`bcdedit /set testsigning on`), set `CrashDumpEnabled` to 2 and a page
file big enough for a kernel dump (6 GB on an 8 GB VM), reboot, sign the driver with a self-signed code-signing
certificate, copy it to `C:\Windows\System32\drivers`, then `sc.exe create waitlab type= kernel binPath=
System32\drivers\waitlab.sys` and `sc.exe start waitlab`.

## License

[MIT](../LICENSE)
