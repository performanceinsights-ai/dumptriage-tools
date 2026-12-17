"""The snippets method of source code sync (website#4414): what is read from a checkout for a source request, what is
sent, and the MCP server and the CLI answering a dump's requests against an API mocked as in test_server."""
import json
import os
from pathlib import Path

import httpx
import pytest
from mcp import Client

from dumptriage_mcp import cli
from dumptriage_mcp.api import DumpTriageApi
from dumptriage_mcp.snippets import (
    MAX_EXCERPT_BYTES,
    MAX_LINE_CHARS,
    SourceRootError,
    SourceTree,
    answer_open_requests,
    excerpt_for,
    file_lines,
)
from test_server import DUMP_ID, FakeApi, dump_row, structured

SRC = "\n".join(f"line {n}" for n in range(1, 101)) + "\n"


def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "acme"
    (root / "driver" / "src").mkdir(parents=True)
    (root / "driver" / "src" / "waitlab.c").write_text(SRC)
    (root / "README.md").write_text("not source\n")
    return root


def request(path="C:\\build\\driver\\src\\waitlab.c", line=33, ref_id="r1", state="open"):
    return {"ref_id": ref_id, "module": "waitlab", "function": "thread_e", "path": path, "line": line,
            "window_start": max(1, line - 20), "window_end": line + 20, "state": state, "answered": state != "open"}


def test_a_build_path_is_found_by_its_longest_suffix_and_only_the_window_is_sent(tmp_path):
    tree = SourceTree(checkout(tmp_path))
    answer, why = excerpt_for(tree, request())
    assert why is None
    assert answer == {"ref_id": "r1", "start_line": 13, "lines": [f"line {n}" for n in range(13, 54)],
                      "client_path": "driver/src/waitlab.c"}


def test_two_files_that_tie_send_nothing(tmp_path):
    root = checkout(tmp_path)
    (root / "other" / "src").mkdir(parents=True)
    (root / "other" / "src" / "waitlab.c").write_text(SRC)
    tree = SourceTree(root)
    assert excerpt_for(tree, request(path="/b/src/waitlab.c"))[1] == "not_found"  # src/waitlab.c in both
    assert excerpt_for(tree, request(path="/b/driver/src/waitlab.c"))[0]["client_path"] == "driver/src/waitlab.c"


@pytest.mark.parametrize("path", ["/home/u/.ssh/id_rsa", "/b/README.md", "/b/.git/config", "/b/secrets/.env.c"])
def test_only_source_files_outside_hidden_directories_are_read(tmp_path, path):
    root = checkout(tmp_path)
    (root / ".ssh").mkdir()
    (root / ".ssh" / "id_rsa.c").write_text(SRC)
    (root / "secrets").mkdir()
    (root / "secrets" / ".env.c").write_text(SRC)
    assert excerpt_for(SourceTree(root), request(path=path))[1] == "not_found"
    assert excerpt_for(SourceTree(root), request(path="/x/.ssh/id_rsa.c"))[1] == "not_found"


def test_a_symlink_out_of_the_checkout_is_never_read(tmp_path):
    root = checkout(tmp_path)
    outside = tmp_path / "elsewhere.c"
    outside.write_text(SRC)
    os.symlink(outside, root / "driver" / "link.c")
    os.symlink(tmp_path, root / "up")
    tree = SourceTree(root)
    assert excerpt_for(tree, request(path="/b/driver/link.c"))[1] == "not_found"
    assert excerpt_for(tree, request(path="/b/elsewhere.c"))[1] == "not_found"


def test_a_line_past_the_end_means_another_build_and_sends_nothing(tmp_path):
    assert excerpt_for(SourceTree(checkout(tmp_path)), request(line=101))[1] == "line_past_end"


def test_long_lines_are_cut_and_an_excerpt_over_the_budget_narrows_around_the_line(tmp_path):
    root = checkout(tmp_path)
    (root / "big.c").write_text("\n".join(("x" * 3000) if n != 50 else "target" for n in range(1, 101)))
    answer, _ = excerpt_for(SourceTree(root), request(path="/b/big.c", line=50))
    assert all(len(line) <= MAX_LINE_CHARS for line in answer["lines"])
    assert len("\n".join(answer["lines"]).encode()) <= MAX_EXCERPT_BYTES
    assert answer["lines"][50 - answer["start_line"]] == "target"


def test_lines_are_numbered_as_a_compiler_counts_them():
    assert file_lines("a\r\nb\x0cc\nd\n") == ["a", "b\x0cc", "d"]


@pytest.mark.parametrize("root", ["/", "~"])
def test_a_whole_disk_or_home_directory_is_not_a_checkout(root):
    with pytest.raises(SourceRootError):
        SourceTree(root)


def _requests_api(requests, accepted=None):
    def answer(req):
        body = json.loads(req.content)
        return httpx.Response(200, json={"accepted": accepted if accepted is not None else [e["ref_id"] for e in body["excerpts"]],
                                         "already_answered": [], "over_budget": [], "secrets_blanked": {}})
    return {
        ("GET", f"/api/v1/dumps/{DUMP_ID}/source-requests"): httpx.Response(200, json=requests),
        ("POST", f"/api/v1/dumps/{DUMP_ID}/source-excerpts"): answer,
    }


async def test_only_open_requests_are_answered_and_the_unanswerable_are_remembered(tmp_path):
    fake = FakeApi(_requests_api([request(), request(ref_id="r2", state="answered"), request(path="/x/gone.c", ref_id="r3")]))
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    skip: set[str] = set()
    summary = await answer_open_requests(api, DUMP_ID, SourceTree(checkout(tmp_path)), skip)
    assert summary.as_dict() == {"open_requests": 2, "accepted": ["r1"], "already_answered": [], "over_budget": [],
                                 "unanswered": {"r3": "not_found"}}
    assert skip == {"r3"}
    post = json.loads(fake.requests[-1].content)
    assert [e["ref_id"] for e in post["excerpts"]] == ["r1"]


async def test_upload_dump_with_a_source_root_asks_for_snippets_and_get_dump_answers(tmp_path, monkeypatch):
    from dumptriage_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "POLL_SECONDS", 0.01)
    dump = tmp_path / "crash.dmp"
    dump.write_bytes(b"MDMP" + b"\0" * 64)
    statuses = iter(["processing", "processing", "delivered"])
    routes = {
        ("POST", "/api/v1/dumps"): httpx.Response(201, json=dump_row("uploaded")),
        ("GET", f"/api/v1/dumps/{DUMP_ID}"): lambda r: httpx.Response(200, json=dump_row(next(statuses))),
        **_requests_api([request()]),
    }
    fake = FakeApi(routes)
    async with Client(fake.client()) as client:
        await client.call_tool("upload_dump", {"path": str(dump), "source_root": str(checkout(tmp_path))})
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID, "wait_seconds": 5}))
    assert b'name="source_snippets"\r\n\r\ntrue' in fake.requests[0].content
    assert result["status"] == "delivered"
    assert "r1" in result["source_requests"]["accepted"]


async def test_without_a_source_root_get_dump_reads_no_source_requests():
    fake = FakeApi({("GET", f"/api/v1/dumps/{DUMP_ID}"): httpx.Response(200, json=dump_row("delivered"))})
    async with Client(fake.client()) as client:
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID}))
    assert "source_requests" not in result
    assert [r.url.path for r in fake.requests] == [f"/api/v1/dumps/{DUMP_ID}"]


async def test_snippets_off_is_reported_and_the_wait_goes_on(tmp_path, monkeypatch):
    from dumptriage_mcp import server as server_mod

    monkeypatch.setattr(server_mod, "POLL_SECONDS", 0.01)
    dump = tmp_path / "crash.dmp"
    dump.write_bytes(b"MDMP")
    statuses = iter(["processing", "delivered"])
    fake = FakeApi({
        ("POST", "/api/v1/dumps"): httpx.Response(201, json=dump_row("uploaded")),
        ("GET", f"/api/v1/dumps/{DUMP_ID}"): lambda r: httpx.Response(200, json=dump_row(next(statuses))),
        ("GET", f"/api/v1/dumps/{DUMP_ID}/source-requests"): httpx.Response(200, json=[request()]),
        ("POST", f"/api/v1/dumps/{DUMP_ID}/source-excerpts"): httpx.Response(403, json={"detail": "source_snippets_off"}),
    })
    async with Client(fake.client()) as client:
        await client.call_tool("upload_dump", {"path": str(dump), "source_root": str(checkout(tmp_path))})
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID, "wait_seconds": 5}))
    assert result["status"] == "delivered" and "source_snippets_off" in result["source_requests"]["error"]


async def test_answer_source_requests_tool_answers_once(tmp_path):
    fake = FakeApi(_requests_api([request()]))
    async with Client(fake.client()) as client:
        result = structured(await client.call_tool("answer_source_requests", {"dump_id": DUMP_ID, "source_root": str(checkout(tmp_path))}))
    assert result["accepted"] == ["r1"]


async def test_the_cli_answers_until_the_analysis_is_done(tmp_path):
    statuses = iter(["processing", "processing", "delivered"])
    fake = FakeApi({
        ("GET", f"/api/v1/dumps/{DUMP_ID}"): lambda r: httpx.Response(200, json=dump_row(next(statuses))),
        **_requests_api([request()]),
    })
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    result = await cli.answer_until_done(api, DUMP_ID, SourceTree(checkout(tmp_path)), wait_seconds=5, poll=0.01)
    assert result["status"] == "delivered" and result["source_requests"]["accepted"] == ["r1", "r1"]


def test_the_cli_refuses_a_home_directory_before_calling_anything(capsys):
    assert cli.main(["answer", DUMP_ID, "--root", "~"]) == 2
    assert "project checkout" in capsys.readouterr().err
