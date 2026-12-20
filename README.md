# dumptriage-tools

Scripts and agents for capturing crash dumps on Windows and Linux (and crash reports on macOS) and sending them to
[DumpTriage](https://performanceinsights.ai/), which analyses crash dumps with AI and returns a root-cause
report: Windows BSOD memory dumps, minidumps (.dmp) and Linux core dumps.

The capture scripts work on their own. You don't need DumpTriage to use them: they only make sure a crash
leaves a dump you can open in WinDbg, gdb or crash.

## Capture configuration

| Script | What it does |
|---|---|
| [`windows/Set-WerLocalDumps.ps1`](windows/Set-WerLocalDumps.ps1) | Windows Error Reporting LocalDumps: full user-mode dumps of crashing processes to a folder you choose |
| [`windows/Set-WerLiveKernelReports.ps1`](windows/Set-WerLiveKernelReports.ps1) | Live kernel reports: kernel dumps Windows takes while it keeps running (for example after a driver timeout), and how often it may take them |
| [`linux/configure-dumps.sh`](linux/configure-dumps.sh) | Raw ELF process cores, unlimited core size, retention, and optionally kdump for kernel crashes |
| [`windows/Start-PerfTrace.ps1`](windows/Start-PerfTrace.ps1) | Performance traces: one WPR capture with [`PerfInsights.wprp`](windows/PerfInsights.wprp) while you reproduce the problem, zipped with its manifest, and `-Upload` to send it (no agent needed) |
| [`linux/configure-tracing.sh`](linux/configure-tracing.sh) | Performance traces: installs `perf`, checks tracefs and frame pointers, and `--capture SECONDS` takes one manual capture with the upload command (no agent needed) |

## Collection scripts

Send dumps or reports without installing an agent.

| Script | What it does |
|---|---|
| [`macos/dumptriage-collect.sh`](macos/dumptriage-collect.sh) | Lists the last week's macOS crash reports, kernel panics and spin/hang reports, lets you pick, and asks before sending. `--spindump` samples a hanging app now; `--profile`, `--sample` and `--xctrace` send a timed performance capture (system-wide spindump, `sample`, Instruments' Time Profiler folded on the Mac) as a performance trace |
| [`rmm/ninjaone/Invoke-DumpTriageCollect.ps1`](rmm/ninjaone/Invoke-DumpTriageCollect.ps1) | A NinjaOne Script Library script: sends each device's new minidumps on a schedule and writes the report link into a custom field ([setup](rmm/ninjaone/README.md)) |
| [`rmm/README.md`](rmm/README.md) | Any other RMM: what it has to do, the upload call, which script or agent per OS, and the `reference` label that routes each report to a client or ticket |

## Agents

Background agents that watch for new dumps, decide by policy whether to submit them (always, ask first,
notify only, or rules), and upload them to the DumpTriage API.

- [`windows/dumptriage-agent/`](windows/dumptriage-agent/): Windows service and tray app (C#, .NET 8)
- [`linux/dumptriage-agent/`](linux/dumptriage-agent/): a single Python 3 file using only the standard library. It runs as a systemd service, a systemd user service, or from cron

An agent needs an API key from [DumpTriage](https://performanceinsights.ai/); the
[API docs](https://performanceinsights.ai/api-docs/) describe the endpoints it uses.

## Coding agents

[`mcp/`](mcp/): an MCP server for Claude Code, Cursor, Codex and other MCP clients. The agent uploads a dump from your
disk, waits for the analysis and reads the report. Set up with one `claude mcp add` line ([setup](mcp/README.md)).

## Lab drivers

Small test drivers that make a dump with a specific shape, for reproducing or testing crash analysis. **They crash
the machine on purpose**: run them only on a throwaway VM.

- [`lab/waitlab/`](lab/waitlab/): a 76-line driver that leaves threads waiting on an ERESOURCE (exclusive and shared
  waiters), a guarded mutex and a WaitAny, then bugchecks 0xE2. Built with clang and lld on Linux, no WDK.

## Downloads

Every [release](https://github.com/performanceinsights-ai/dumptriage-tools/releases/latest) carries each script
on its own, the Windows agent built (`dumptriage-agent-windows-x64.zip`: agent, tray app and installer), the Linux
agent with `configure-dumps.sh` and `configure-tracing.sh` (`dumptriage-agent-linux.tar.gz`), and `SHA256SUMS`. The newest of each is always at
`https://github.com/performanceinsights-ai/dumptriage-tools/releases/latest/download/<file>`, and listed on
[performanceinsights.ai/downloads](https://performanceinsights.ai/downloads/). A `v*` tag publishes a release
(`.github/workflows/release.yml`).

Each asset carries a build-provenance attestation from that workflow (#65). `SHA256SUMS` sits in the same release, so
it only catches a broken download; the attestation shows the file was built by this repository's release workflow:

```
gh attestation verify dumptriage-agent-windows-x64.zip -R performanceinsights-ai/dumptriage-tools
```

## Tracing contracts

Automated performance-trace capture (website#1999) is defined once here so the three platforms cannot drift:

- [`schemas/tracing-config.schema.json`](schemas/tracing-config.schema.json): the `tracing` config section (off by default,
  `backend`, `triggers[]`, limits, submission policy defaulting to `AskFirst`). Same keys in the Windows agent, the Linux
  agent and `~/.config/dumptriage/tracing.json` on macOS.
- [`schemas/trace-manifest.schema.json`](schemas/trace-manifest.schema.json): the `manifest.json` uploaded with every trace.
  It carries the host token, never the hostname.
- [`tests/fixtures/tracing/triggers.json`](tests/fixtures/tracing/triggers.json): metric series in, `fire` / `no_fire` /
  `cooldown` / `capped` out. Its `semantics` list defines the rules; the Python suite holds a reference evaluator, and every
  platform's trigger loop is tested against every case.

Both schemas are release assets, and the website copies them for its own validation.

## Tests

```sh
python3 -m unittest discover -s linux/dumptriage-agent/tests
dotnet test windows/dumptriage-agent/tests/DumpTriage.Common.Tests
dotnet test windows/dumptriage-agent/tests/DumpTriageAgent.Tests
pwsh -NoProfile -File windows/dumptriage-agent/installer/tests/Test-Install.ps1
bash macos/tests/test_collect.sh
bash linux/tests/test_configure_tracing.sh
(cd mcp && python3 -m pytest tests -q)   # needs mcp, httpx, pytest and pytest-asyncio installed
bash linux/tests/test_install_perfetto.sh
pwsh -NoProfile -File rmm/ninjaone/tests/Run-Tests.ps1
```

`.github/workflows/macos-trace-capture.yml` (run by hand from the Actions tab, and on a PR that changes it or
`macos/tests/burn.c`) captures real `spindump`, `sample` and
`xctrace` output on GitHub's macOS 14, 15 and 26 runners and keeps it as a build artifact for 30 days, for testing the
service's macOS trace parsers on current macOS output (#41).

## Security

Report vulnerabilities to hello@performanceinsights.ai (subject "Security"), not in a public issue.

## License

[MIT](LICENSE)
