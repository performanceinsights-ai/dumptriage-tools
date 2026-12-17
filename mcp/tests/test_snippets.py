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
    summary = await answer_open_requests(api, DUMP_ID, SourceTree(checkout(tmp_path)), skip=skip)
    assert summary.as_dict() == {"open_requests": 2, "accepted": ["r1"], "already_answered": [], "over_budget": [],
                                 "unanswered": {"r3": "not_found"}}
    assert skip == {"r3"}
    post = json.loads(fake.requests[-1].content)
    assert [e["ref_id"] for e in post["excerpts"]] == ["r1"]


def _analysis(requests, *, refuse=None):
    """Routes for a dump whose analysis stays `processing` until its source requests are answered, then is
    `delivered`: the background answering and get_dump's polls can interleave in any order."""
    state = {"answered": False}

    def excerpts(req):
        if refuse:
            state["answered"] = True
            return httpx.Response(refuse[0], json={"detail": refuse[1]})
        state["answered"] = True
        body = json.loads(req.content)
        return httpx.Response(200, json={"accepted": [e["ref_id"] for e in body["excerpts"]], "already_answered": [],
                                         "over_budget": [], "secrets_blanked": {}})

    return {
        ("POST", "/api/v1/dumps"): httpx.Response(201, json=dump_row("uploaded")),
        ("GET", f"/api/v1/dumps/{DUMP_ID}"): lambda r: httpx.Response(
            200, json=dump_row("delivered" if state["answered"] else "processing")),
        ("GET", f"/api/v1/dumps/{DUMP_ID}/source-requests"): httpx.Response(200, json=requests),
        ("POST", f"/api/v1/dumps/{DUMP_ID}/source-excerpts"): excerpts,
    }


@pytest.fixture
def fast_polls(monkeypatch):
    from dumptriage_mcp import server as server_mod
    from dumptriage_mcp import snippets as snippets_mod

    monkeypatch.setattr(server_mod, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(snippets_mod, "ANSWER_POLL_SECONDS", 0.01)


async def test_upload_dump_with_a_source_root_asks_for_snippets_and_answers_while_get_dump_stays_read_only(tmp_path, fast_polls):
    dump = tmp_path / "crash.dmp"
    dump.write_bytes(b"MDMP" + b"\0" * 64)
    fake = FakeApi(_analysis([request()]))
    async with Client(fake.client()) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        await client.call_tool("upload_dump", {"path": str(dump), "source_root": str(checkout(tmp_path))})
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID, "wait_seconds": 5}))
    assert tools["get_dump"].annotations.read_only_hint is True  # it sends nothing itself
    assert b'name="source_snippets"\r\n\r\ntrue' in fake.requests[0].content
    assert result["status"] == "delivered"
    assert result["source_requests"]["accepted"] == ["r1"]


async def test_without_a_source_root_get_dump_reads_no_source_requests():
    fake = FakeApi({("GET", f"/api/v1/dumps/{DUMP_ID}"): httpx.Response(200, json=dump_row("delivered"))})
    async with Client(fake.client()) as client:
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID}))
    assert "source_requests" not in result
    assert [r.url.path for r in fake.requests] == [f"/api/v1/dumps/{DUMP_ID}"]


async def test_snippets_off_is_reported_and_the_wait_goes_on(tmp_path, fast_polls):
    dump = tmp_path / "crash.dmp"
    dump.write_bytes(b"MDMP")
    fake = FakeApi(_analysis([request()], refuse=(403, "source_snippets_off")))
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
    from dumptriage_mcp.snippets import AnswerSummary, answer_until_done

    fake = FakeApi(_analysis([request()]))
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    summary = AnswerSummary()
    status = await answer_until_done(api, DUMP_ID, SourceTree(checkout(tmp_path)), summary, max_seconds=5, poll=0.01)
    assert status == "delivered" and summary.accepted == ["r1"]


def test_the_cli_refuses_a_home_directory_before_calling_anything(capsys):
    assert cli.main(["answer", DUMP_ID, "--root", "~"]) == 2
    assert "project checkout" in capsys.readouterr().err


# --- review round 1 (dumptriage-tools#92) ---------------------------------------------------------------------------


def test_a_lone_carriage_return_ends_a_line_and_is_never_sent(tmp_path):
    root = checkout(tmp_path)
    (root / "cr.c").write_bytes(b"a\r\nb /* x\ry */\nc\n")
    assert file_lines("a\r\nb /* x\ry */\nc\n") == ["a", "b /* x", "y */", "c"]
    answer, _ = excerpt_for(SourceTree(root), request(path="/b/cr.c", line=2))
    assert not any("\r" in line or "\n" in line for line in answer["lines"])


def test_a_directory_above_home_or_a_hidden_one_is_not_a_checkout(tmp_path, monkeypatch):
    home = tmp_path / "home" / "dev"
    (home / ".config" / "app").mkdir(parents=True)
    (home / "src" / "acme").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for root in (tmp_path / "home", home, home / ".." / "..", home / ".config" / "app"):
        with pytest.raises(SourceRootError):
            SourceTree(root)
    assert SourceTree(home / "src" / "acme").root == (home / "src" / "acme").resolve()


def test_an_unreadable_file_is_skipped_not_raised(tmp_path):
    root = checkout(tmp_path)
    target = root / "driver" / "src" / "waitlab.c"
    target.chmod(0)
    try:
        if os.access(target, os.R_OK):
            pytest.skip("running as root: chmod 0 does not stop reads")
        assert excerpt_for(SourceTree(root), request())[1] == "unreadable"
    finally:
        target.chmod(0o644)


async def test_the_budget_is_shared_so_no_answer_leaves_the_others_nothing(tmp_path):
    root = checkout(tmp_path)
    wide = "\n".join("y" * 900 for _ in range(100)) + "\n"
    for n in range(9):
        (root / f"f{n}.c").write_text(wide)
    reqs = [request(path=f"/b/f{n}.c", line=50, ref_id=f"r{n}") for n in range(9)]
    fake = FakeApi(_requests_api(reqs))
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    summary = await answer_open_requests(api, DUMP_ID, SourceTree(root))
    sent = [e for req in fake.requests if req.method == "POST" for e in json.loads(req.content)["excerpts"]]
    assert len(sent) == 9 and summary.accepted == [f"r{n}" for n in range(9)]
    assert sum(len("\n".join(e["lines"]).encode()) for e in sent) <= MAX_EXCERPT_BYTES
    assert all(e["start_line"] <= 50 < e["start_line"] + len(e["lines"]) for e in sent)
    assert max(len(json.loads(req.content)["excerpts"]) for req in fake.requests if req.method == "POST") <= 8


def test_a_client_path_over_the_apis_limit_is_left_out(tmp_path):
    root = checkout(tmp_path)
    deep = root
    for _ in range(12):
        deep = deep / ("d" * 100)
    deep.mkdir(parents=True)
    (deep / "deep.c").write_text(SRC)
    answer, _ = excerpt_for(SourceTree(root), request(path="/b/deep.c"))
    assert "client_path" not in answer and answer["lines"]


def test_a_checkout_over_the_index_cap_answers_nothing(tmp_path, monkeypatch):
    from dumptriage_mcp import snippets as snippets_mod

    root = checkout(tmp_path)
    for n in range(3):
        (root / f"extra{n}.c").write_text(SRC)
    monkeypatch.setattr(snippets_mod, "MAX_INDEX_FILES", 2)
    assert excerpt_for(SourceTree(root), request())[1] == "checkout_too_large"


# --- review round 2 (dumptriage-tools#92) ---------------------------------------------------------------------------


@pytest.mark.parametrize("root", ["home/alice", "mnt/c", "home"])
def test_someone_elses_home_or_a_mounted_drive_is_not_a_checkout(tmp_path, monkeypatch, root):
    from dumptriage_mcp import snippets as snippets_mod

    me = tmp_path / "home" / "dev"
    me.mkdir(parents=True)
    (tmp_path / root).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: me))
    monkeypatch.setattr(snippets_mod, "_HOMES", (str(tmp_path / "home"),))
    monkeypatch.setattr(snippets_mod, "_MOUNTS", (str(tmp_path / "mnt"),))
    with pytest.raises(SourceRootError):
        SourceTree(tmp_path / root)


def test_a_worktree_inside_a_projects_hidden_directory_is_a_checkout(tmp_path, monkeypatch):
    me = tmp_path / "home" / "dev"
    wt = me / "src" / "acme" / ".claude" / "worktrees" / "fix-1"
    wt.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: me))
    assert SourceTree(wt).root == wt.resolve()


async def test_one_answerable_frame_among_many_keeps_its_whole_window(tmp_path):
    root = checkout(tmp_path)
    (root / "wide.c").write_text("\n".join("z" * 100 for _ in range(100)) + "\n")
    reqs = [request(path="/b/wide.c", line=50, ref_id="r0")] + [request(path=f"/b/gone{n}.c", ref_id=f"g{n}") for n in range(7)]
    fake = FakeApi(_requests_api(reqs))
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    await answer_open_requests(api, DUMP_ID, SourceTree(root))
    (sent,) = json.loads(fake.requests[-1].content)["excerpts"]
    assert (sent["start_line"], len(sent["lines"])) == (30, 41)


async def test_a_network_error_is_recorded_and_retried_and_a_refusal_ends_the_answering(tmp_path):
    from dumptriage_mcp.snippets import AnswerSummary, answer_until_done

    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom", request=req)
        return httpx.Response(403, json={"detail": "source_snippets_off"})

    routes = _analysis([request()])
    routes[("POST", f"/api/v1/dumps/{DUMP_ID}/source-excerpts")] = flaky
    fake = FakeApi(routes)
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    summary = AnswerSummary()
    status = await answer_until_done(api, DUMP_ID, SourceTree(checkout(tmp_path)), summary, max_seconds=5, poll=0.01)
    assert calls["n"] == 2  # retried after the network error, stopped at the 403
    assert status == "processing" and "source_snippets_off" in summary.error and summary.fatal


async def test_an_unexpected_error_is_reported_not_lost(tmp_path, monkeypatch):
    from dumptriage_mcp import snippets as snippets_mod
    from dumptriage_mcp.snippets import AnswerSummary, answer_until_done

    async def broken(*a, **k):
        raise KeyError("ref_id")

    monkeypatch.setattr(snippets_mod, "answer_open_requests", broken)
    fake = FakeApi(_analysis([request()]))
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    summary = AnswerSummary()
    await answer_until_done(api, DUMP_ID, SourceTree(checkout(tmp_path)), summary, max_seconds=5, poll=0.01)
    assert "source answering stopped" in summary.error


async def test_a_reupload_with_another_checkout_replaces_the_answering_and_keeps_the_record(tmp_path, fast_polls):
    dump = tmp_path / "crash.dmp"
    dump.write_bytes(b"MDMP")
    wrong = tmp_path / "wrong"
    (wrong / "src").mkdir(parents=True)
    right = checkout(tmp_path)
    fake = FakeApi(_analysis([request()]))
    async with Client(fake.client()) as client:
        await client.call_tool("upload_dump", {"path": str(dump), "source_root": str(wrong)})
        await client.call_tool("upload_dump", {"path": str(dump), "source_root": str(right)})
        result = structured(await client.call_tool("get_dump", {"dump_id": DUMP_ID, "wait_seconds": 5}))
        more = structured(await client.call_tool("answer_source_requests", {"dump_id": DUMP_ID, "source_root": str(right)}))
    assert result["source_requests"]["accepted"] == ["r1"]
    assert more["accepted"] == ["r1", "r1"]  # the same dump's record, not a fresh one


# --- review round 3 (dumptriage-tools#92) ---------------------------------------------------------------------------


def test_a_top_level_checkout_is_fine_when_home_is_slash_root(monkeypatch):
    """A container or CI job runs as root with WORKDIR /app: /root's parent is /, which must not refuse /app."""
    from dumptriage_mcp import snippets as snippets_mod

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/root")))
    assert not snippets_mod._too_broad(Path("/app/acme"))
    assert not snippets_mod._too_broad(Path("/workspace/src"))
    assert snippets_mod._too_broad(Path("/root")) and snippets_mod._too_broad(Path("/"))


@pytest.mark.parametrize("parts", [("media", "rob", "DATA"), ("run", "media", "rob", "DATA")])
def test_a_drive_mounted_under_the_users_name_is_not_a_checkout(tmp_path, monkeypatch, parts):
    from dumptriage_mcp import snippets as snippets_mod

    drive = tmp_path.joinpath(*parts)
    drive.mkdir(parents=True)
    monkeypatch.setattr(snippets_mod, "_USER_MOUNTS", (str(tmp_path / "media"), str(tmp_path / "run" / "media")))
    with pytest.raises(SourceRootError):
        SourceTree(drive)
    (drive / "projects" / "acme").mkdir(parents=True)
    assert SourceTree(drive / "projects" / "acme")  # a project on the drive is fine


async def test_bytes_count_after_each_post_so_a_cancelled_pass_still_counts(tmp_path):
    from dumptriage_mcp.snippets import AnswerSummary

    root = checkout(tmp_path)
    for n in range(9):
        (root / f"f{n}.c").write_text(SRC)
    reqs = [request(path=f"/b/f{n}.c", ref_id=f"r{n}") for n in range(9)]
    posts = {"n": 0}

    def second_post_hangs(req):
        posts["n"] += 1
        if posts["n"] == 2:
            raise httpx.ReadTimeout("slow", request=req)
        body = json.loads(req.content)
        return httpx.Response(200, json={"accepted": [e["ref_id"] for e in body["excerpts"]], "already_answered": [],
                                         "over_budget": [], "secrets_blanked": {}})

    routes = _requests_api(reqs)
    routes[("POST", f"/api/v1/dumps/{DUMP_ID}/source-excerpts")] = second_post_hangs
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(FakeApi(routes).handler))
    summary = AnswerSummary()
    await answer_open_requests(api, DUMP_ID, SourceTree(root), summary)
    assert len(summary.accepted) == 8 and summary.sent_bytes > 0 and "slow" in summary.error and not summary.fatal


async def test_a_reuploads_answering_keeps_the_window_of_the_first_request(tmp_path):
    from dumptriage_mcp import snippets as snippets_mod
    from dumptriage_mcp.snippets import AnswerSummary, answer_until_done, loop_time

    fake = FakeApi({
        ("GET", f"/api/v1/dumps/{DUMP_ID}"): httpx.Response(200, json=dump_row("processing")),
        ("GET", f"/api/v1/dumps/{DUMP_ID}/source-requests"): httpx.Response(200, json=[]),
    })
    api = DumpTriageApi("dts_test", "https://api.example.test", httpx.MockTransport(fake.handler))
    summary = AnswerSummary()
    summary.first_request_at = loop_time() - snippets_mod.ANSWER_WINDOW_SECONDS + 0.05  # its window ends in 50 ms
    started = loop_time()
    await answer_until_done(api, DUMP_ID, SourceTree(checkout(tmp_path)), summary, max_seconds=30, poll=0.01)
    assert loop_time() - started < 5
