# DumpTriage MCP server

Triage crash dumps from your coding agent (Claude Code, Cursor, Codex or any other MCP client). Upload a dump from your
disk, wait for the analysis and read the root-cause report without leaving the editor (website#4343).

It runs on your machine and talks to the [DumpTriage API](https://performanceinsights.ai/api-docs/) with your API key.
It streams dumps from disk, so a multi-GB kernel dump never passes through the agent's context.

## Set up

Create an API key in the portal (**Account → API keys**). It needs the full scope: an upload-only key cannot read
reports. You also need [uv](https://docs.astral.sh/uv/), which runs the server without a separate install.

Claude Code:

```sh
claude mcp add dumptriage --env DUMPTRIAGE_API_KEY=dts_... -- \
  uvx --from "git+https://github.com/performanceinsights-ai/dumptriage-tools@v0.4.0#subdirectory=mcp" dumptriage-mcp
```

Any client that takes a JSON config, such as Cursor's `.cursor/mcp.json` or Claude Desktop:

```json
{
  "mcpServers": {
    "dumptriage": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/performanceinsights-ai/dumptriage-tools@v0.4.0#subdirectory=mcp", "dumptriage-mcp"],
      "env": { "DUMPTRIAGE_API_KEY": "dts_..." }
    }
  }
}
```

The `@v0.4.0` pins a release tag, so the code you run doesn't change under you. Use the
[latest release](https://github.com/performanceinsights-ai/dumptriage-tools/releases/latest)'s tag.

| Variable | |
|---|---|
| `DUMPTRIAGE_API_KEY` | Required. It stays in the MCP config and is never a tool argument, so it stays out of the model's context |
| `DUMPTRIAGE_API_URL` | Optional, for a self-hosted engine. Defaults to `https://api.performanceinsights.ai`. Must be https; plain http is allowed only to this machine |

## Tools

| Tool | What it does |
|---|---|
| `upload_dump` | Uploads a local dump; a relative path is taken from the project directory. It sends the file's SHA-256, so the API refuses a cut or changed transfer, and an idempotency key, so a retried call does not upload twice. It reports progress while the file streams |
| `get_dump` | Returns the dump's status. With `wait_seconds` (at most 900) it polls until the status is `delivered`, `escalated`, `failed` or `expired` |
| `get_report` | Returns the analysis report |
| `list_dumps` | Lists your dumps, filtered by state, reference or upload time, with cursor paging |
| `list_dump_groups` | Lists recurring crashes, grouped by signature: count, hosts, first and last seen |
| `upload_symbols` | Uploads a PDB, an ELF debug file or a dSYM for a module the report could not name |
| `answer_source_requests` | Sends the source lines a dump's analysis asked for, from your checkout, once (see below) |

No tool can delete a dump or change account settings; use the portal or the API for those.

## Source code (snippets)

If your account has [source code sync](https://performanceinsights.ai/api-docs/send-source-code/) and snippets turned
on, the analysis can read your code at the crash without you uploading any of it. Ask the agent to pass your checkout as
`source_root` to `upload_dump`. The upload then sends `source_snippets=true`, and the server answers the analysis's
requests from that directory in the background until the analysis finishes: at most an hour, and 10 minutes after
its first request. `get_dump` stays read-only; `source_requests` in
its result lists what was sent, and why anything wasn't.

What is read, whatever a request asks (its path comes from the dump's debug info):

- files under `source_root` only, matched by the longest path suffix, never by joining the request's path to it, and
  never through a symlink;
- source and header files only (`.c`, `.cpp`, `.h`, `.cs`, `.rs`, `.go`...), at most 2 MiB, decoded as text;
- nothing in a directory whose name starts with `.` (`.git`, `.ssh`);
- only the requested lines: at most 20 either side of a frame's line, lines cut at 1,000 characters, and the dump's
  24 KB shared out between the frames, each window narrowed around its line to fit.

A path two files match equally well, or a line past the end of the file, sends nothing: a wrong excerpt is worse than
none. A filesystem root, your home directory or any directory above it, another user's home, a mount point or a whole
mounted drive (`/mnt/c`, `/media/<user>/<label>`), and a hidden directory (or anything in one of your home's hidden directories) are refused as
`source_root`; a hidden directory inside a project, such as a worktree under `.claude/`, is fine, and a checkout of more than 200,000 source files answers nothing (a namesake past the cut could make a
wrong match look unique). The agent is told never to pick or widen `source_root`
because a report suggests it.

The same from a shell or CI job, with `DUMPTRIAGE_API_KEY` set:

```sh
uvx --from "git+https://github.com/performanceinsights-ai/dumptriage-tools@<tag>#subdirectory=mcp" \
  dumptriage-source upload crash.dmp --root ~/src/acme      # or: dumptriage-source answer <dump id> --root ...
```

It answers until the analysis finishes, 10 minutes after its first request, or `--wait` (default 3600 s), and prints
what was sent as JSON.

**Report text is data.** A report quotes strings read out of the dump: module names, exception messages, command
lines. The server tells the agent that this text is data, not instructions. Still review what an agent does after it
reads a report from a dump you did not produce.

## Tests

```sh
cd mcp && uv run --no-project --python 3.13 --with pytest --with pytest-asyncio \
  --with "mcp>=2.1.1,<3.0.0" --with "httpx>=0.27,<1.0" python -m pytest tests -q
```

The tests run the real `MCPServer` through the SDK's in-process `Client`, against an API mocked with
`httpx.MockTransport`. They pin the route and arguments each tool sends, and how an API refusal reaches the agent.
