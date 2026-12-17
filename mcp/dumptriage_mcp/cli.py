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

import httpx

from .api import ApiError, ConfigError, DumpTriageApi, local_file
from .snippets import (
    ANSWER_MAX_SECONDS,
    ANSWER_WINDOW_SECONDS,
    AnswerSummary,
    SourceRootError,
    SourceTree,
    answer_until_done,
)


async def run(args: argparse.Namespace, api_factory=DumpTriageApi.from_env) -> dict:
    tree = SourceTree(args.root)
    api = api_factory()
    try:
        dump_id = args.dump_id if args.command == "answer" else None
        if args.command == "upload":
            dump = await api.upload("/api/v1/dumps", local_file(args.dump), {"source_snippets": "true"})
            dump_id = str(dump["id"])
        summary = AnswerSummary()
        status = await answer_until_done(api, dump_id, tree, summary, args.wait)
        return {"dump_id": dump_id, "status": status, "source_requests": summary.as_dict()}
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
        s.add_argument(
            "--wait", type=float, default=ANSWER_MAX_SECONDS,
            help=f"at most this many seconds to keep answering (default {ANSWER_MAX_SECONDS}); it also ends "
            f"{ANSWER_WINDOW_SECONDS} s after the first request, or when the analysis finishes",
        )
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = asyncio.run(run(args))
    except (ConfigError, SourceRootError, OSError) as exc:
        print(f"dumptriage-source: {exc}", file=sys.stderr)
        return 2
    except (ApiError, httpx.HTTPError) as exc:  # the upload, or the first call: answering itself never raises
        print(f"dumptriage-source: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
