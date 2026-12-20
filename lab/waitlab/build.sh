#!/usr/bin/env bash
# Builds waitlab.sys on Linux with clang and lld (Ubuntu: clang-18, lld-18, llvm-18). No WDK: the driver declares the
# few ntoskrnl exports it calls, and llvm-dlltool makes their import library from ntoskrnl.def.
set -euo pipefail
cd "$(dirname "$0")"
out="${1:-waitlab.sys}"
llvm-dlltool-18 -m i386:x86-64 -d ntoskrnl.def -l ntoskrnl.lib
# -fasynchronous-unwind-tables: without it -ffreestanding emits no .pdata, the kernel can't unwind past the driver, and
# an exception in it bugchecks 0x1E where a real driver gives 0x7E.
# -g -gcodeview and lld's /debug write waitlab.pdb with line info. -fdebug-compilation-dir=. and
# /pdbsourcepath keep the build machine's directory out of it: kd names the source C:\src\waitlab\waitlab.c.
clang --target=x86_64-pc-windows-msvc -O1 -c -ffreestanding -fno-stack-protector -mno-red-zone -fno-builtin -fasynchronous-unwind-tables -Wall \
  -g -gcodeview -fdebug-compilation-dir=. waitlab.c -o waitlab.obj
# /tsaware:no: lld sets TERMINAL_SERVER_AWARE on a /driver image, and Server 2025 then refuses to load it with
# "Attempt to access invalid address" (487). /filealign:0x1000 and the 10.0 versions match an inbox driver.
lld-link-18 /driver /subsystem:native,10.0 /osversion:10.0 /filealign:0x1000 /base:0x1C0000000 /tsaware:no \
  /entry:DriverEntry /nodefaultlib /release /debug /pdbsourcepath:C:\\src\\waitlab "/pdb:${out%.sys}.pdb" "/pdbaltpath:%_PDB%" "/out:$out" waitlab.obj ntoskrnl.lib
rm -f waitlab.obj ntoskrnl.lib
sha256sum "$out" "${out%.sys}.pdb"
