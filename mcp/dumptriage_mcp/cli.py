"""dumptriage-source: the snippets method of source code sync from a shell or a CI job (website#4414), for a client
that is not a coding agent. The MCP server's get_dump does the same for an agent.

    dumptriage-source upload crash.dmp --root ~/src/acme      # upload with source_snippets=true, then answer
    dumptriage-source answer <dump id> --root ~/src/acme      # answer a dump uploaded some other way

Both answer the dump's source requests from the checkout until the analysis finishes or --wait runs out, and print what
was sent as JSON. The rules on what is read are snippets.py's. Needs DUMPTRIAGE_API_KEY (and DUMPTRIAGE_API_URL for a
self-hosted engine), and an account with source code sync and snippets turned on.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

from .api import ApiError, ConfigError, DumpTriageApi, local_file
from .server import FINAL_STATUSES
from .snippets import SourceRootError, SourceTree, answer_open_requests

POLL_SECONDS = 5.0
# The backend waits at most 600 s for snippets (source_wait_seconds); past that the analysis has moved on.
DEFAULT_WAIT_SECONDS = 600


async def answer_until_done(api: DumpTriageApi, dump_id: str, tree: SourceTree, wait_seconds: float, poll=POLL_SECONDS) -> dict:
    totals: dict = {"accepted": [], "already_answered": [], "over_budget": [], "unanswered": {}}
    skip: set[str] = set()
    deadline = time.monotonic() + wait_seconds
    while True:
        dump, _ = await api.get_json(f"/api/v1/dumps/{dump_id}")
        status = dump.get("status")
        if status not in FINAL_STATUSES:
            summary = (await answer_open_requests(api, dump_id, tree, skip)).as_dict()
            for key in ("accepted", "already_answered", "over_budget"):
                totals[key] += summary[key]
            totals["unanswered"].update(summary["unanswered"])
        if status in FINAL_STATUSES or time.monotonic() >= deadline:
            return {"dump_id": dump_id, "status": status, "source_requests": totals}
        await asyncio.sleep(min(poll, max(0.0, deadline - time.monotonic())))


async def run(args: argparse.Namespace, api_factory=DumpTriageApi.from_env) -> dict:
    tree = SourceTree(args.root)
    api = api_factory()
    try:
        dump_id = args.dump_id if args.command == "answer" else None
        if args.command == "upload":
            dump = await api.upload("/api/v1/dumps", local_file(args.dump), {"source_snippets": "true"})
            dump_id = str(dump["id"])
        return await answer_until_done(api, dump_id, tree, args.wait)
    finally:
        await api.aclose()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dumptriage-source", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    up = sub.add_parser("upload", help="upload a dump with source_snippets=true, then answer its source requests")
    up.add_argument("dump", help="local path of the dump")
    ans = sub.add_parser("answer", help="answer the source requests of a dump already uploaded")
    ans.add_argument("dump_id")
    for s in (up, ans):
        s.add_argument("--root", required=True, help="the checkout of the code the crashing modules were built from")
        s.add_argument("--wait", type=float, default=DEFAULT_WAIT_SECONDS, help=f"seconds to keep answering (default {DEFAULT_WAIT_SECONDS})")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = asyncio.run(run(args))
    except (ConfigError, SourceRootError, OSError) as exc:
        print(f"dumptriage-source: {exc}", file=sys.stderr)
        return 2
    except ApiError as exc:
        print(f"dumptriage-source: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
