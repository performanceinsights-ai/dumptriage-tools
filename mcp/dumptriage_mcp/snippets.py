"""Answers a dump's source requests from a local checkout: the snippets method of source code sync (website#4414,
website docs/prd-source-code-sync-v1.html §5.3 A).

When an account has opted in and turned snippets on, and an upload sent `source_snippets=true`, the analysis lists the
lines it wants (GET /api/v1/dumps/{id}/source-requests: a build-machine path, a line and the window around it) and waits
a while for POST /api/v1/dumps/{id}/source-excerpts. This module finds each requested file in the developer's checkout
and sends only the lines of the window, nothing else.

What it will read, whatever a request asks (a request's path comes from the dump's debug info, so it is not trusted):
- files under the root only, found by the longest matching path suffix, never by joining the request's path to a
  directory; a symlink, or a file that resolves outside the root, is never read;
- only files with a source or header extension (the backend's archive list), at most 2 MiB, that decode as text;
- never anything in a directory whose name starts with `.` (`.git`, `.ssh`, `.env.d`...);
- a match that two files tie on is ambiguous and sends nothing: a wrong excerpt is worse than none (PRD §11 item 5).

The backend blanks known secret shapes again before it stores an answer, and refuses lines outside the window.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .api import FINAL_STATUSES, ApiError

# The backend's source_archive.TEXT_EXTENSIONS: the files an archive may hold are the files a client may send.
TEXT_EXTENSIONS = frozenset(
    {
        "c", "h", "cc", "cpp", "cxx", "c++", "cp", "hh", "hpp", "hxx", "h++", "inl", "ipp", "tpp", "tcc", "ixx",
        "cppm", "ccm", "cxxm", "m", "mm", "s", "asm", "inc", "def", "idl", "rc", "mc", "cu", "cuh",
        "rs", "go", "cs", "vb", "fs", "fsi", "d", "zig", "swift", "f", "f90", "f95", "for", "pas", "ada", "adb", "ads",
        "hlsl", "glsl",
    }
)
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_INDEX_FILES = 200_000
# The backend's limits (source_requests.py): longer lines are refused, so they are cut here; at most 8 answers a post.
MAX_LINE_CHARS = 1000
MAX_EXCERPT_BYTES = 24 * 1024
MAX_ANSWERS_PER_POST = 8
MAX_CLIENT_PATH = 1024

_SEP = re.compile(r"[\\/]+")


class SourceRootError(ValueError):
    """The directory given as the checkout can't be one."""


def path_parts(path: str) -> tuple[str, ...]:
    """A path's components, lower-cased, `\\` and `/` alike, a drive letter and `.` dropped: compared from the right,
    as the backend's source_refs.path_parts does."""
    parts = [p for p in _SEP.split(path.strip()) if p and p != "."]
    if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
        parts = parts[1:]
    return tuple(p.lower() for p in parts)


def _suffix_len(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    n = 0
    while n < min(len(a), len(b)) and a[-1 - n] == b[-1 - n]:
        n += 1
    return n


def _is_source(name: str) -> bool:
    return "." in name and name.rsplit(".", 1)[-1].lower() in TEXT_EXTENSIONS


def _decode(data: bytes) -> str | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError:
            return None
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return None
    return None if "\x00" in text else text


_LINE_END = re.compile(r"\r\n|\r|\n")


def file_lines(text: str) -> list[str]:
    """Lines as a compiler numbers them: \\r\\n, \\n and a lone \\r each end one (GCC and MSVC count a lone \\r too, and the
    API refuses a line holding one), a form feed or \\x1c does not (unlike str.splitlines), and no empty line after a
    final line end."""
    lines = _LINE_END.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


# Directories that hold users' homes, and where other disks are mounted: neither they nor anything one level below them
# (someone's home, a whole mounted drive such as WSL's /mnt/c) is a checkout.
_HOMES = ("/home", "/Users", "C:/Users")
_MOUNTS = ("/mnt", "/media", "/Volumes", "/run/media")
# Where desktop Linux mounts a drive one level further down, under the user's name: /media/<user>/<label>.
_USER_MOUNTS = ("/media", "/run/media")


def _fold(path: Path) -> Path:
    # macOS and Windows compare paths without case, so `/users` is `/Users` there.
    return Path(str(path).casefold()) if sys.platform in ("darwin", "win32") else path


def _too_broad(path: Path) -> bool:
    """A filesystem root; the home directory or any directory above it; a directory of homes or someone's home in it;
    a mount point or a whole mounted drive; a hidden directory, or anything in a hidden directory of the home
    (`~/.config/app`). None is a checkout, and each puts other projects, other users' files or settings in reach. A
    hidden directory inside a project (`<repo>/.claude/worktrees/x`) is fine."""
    p = _fold(path)
    home = _fold(Path.home().resolve())
    homes = {_fold(Path(h)) for h in _HOMES}
    if home.parent != Path(home.anchor):  # HOME=/root (a container, CI) must not refuse every top-level directory
        homes.add(home.parent)
    mounts = {_fold(Path(m)) for m in _MOUNTS}
    user_mounts = {_fold(Path(m)) for m in _USER_MOUNTS}
    if p == Path(p.anchor) or home.is_relative_to(p):
        return True
    if p in homes or p.parent in homes or p in mounts or p.parent in mounts or p.parent.parent in user_mounts:
        return True
    if os.path.ismount(path):  # any other mounted drive's root
        return True
    if p.name.startswith("."):
        return True
    return p.is_relative_to(home) and p.relative_to(home).parts[0].startswith(".")


class SourceTree:
    """A local checkout, indexed once by its source files' relative paths."""

    def __init__(self, root: str | Path):
        path = Path(root).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        path = path.resolve()
        if not path.is_dir():
            raise SourceRootError(f"source root is not a directory: {path}")
        if _too_broad(path):
            raise SourceRootError(f"source root must be a project checkout, not {path}")
        self.root = path
        self._index: list[tuple[tuple[str, ...], str]] | None = None
        self.truncated = False

    def _build(self) -> list[tuple[tuple[str, ...], str]]:
        found: list[tuple[tuple[str, ...], str]] = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            rel_dir = Path(dirpath).relative_to(self.root)
            for name in filenames:
                if name.startswith(".") or not _is_source(name) or os.path.islink(os.path.join(dirpath, name)):
                    continue
                rel = (rel_dir / name).as_posix()
                try:
                    rel.encode("utf-8")  # a name os.walk could only decode with surrogates can't be sent
                except UnicodeEncodeError:
                    continue
                found.append((path_parts(rel), rel))
                if len(found) > MAX_INDEX_FILES:
                    # A namesake past the cut could make a match look unique: answer nothing from this tree.
                    self.truncated = True
                    return []
        return found

    def ensure_index(self) -> None:
        if self._index is None:
            self._index = self._build()

    def find(self, ref_path: str) -> str | None:
        """The relative path of the one file whose path ends like `ref_path` for the most components, or None when
        none shares the file name or two tie."""
        self.ensure_index()
        want = path_parts(ref_path)
        if not want or not _is_source(want[-1]):
            return None
        best, best_len, tie = None, 0, False
        for parts, rel in self._index:
            n = _suffix_len(want, parts)
            if n > best_len:
                best, best_len, tie = rel, n, False
            elif n == best_len and n > 0:
                tie = True
        return None if tie or best_len == 0 else best

    def read_lines(self, rel: str) -> list[str] | None:
        path = self.root / rel
        try:
            if path.is_symlink():
                return None
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(self.root) or not resolved.is_file():
                return None
            if resolved.stat().st_size > MAX_FILE_BYTES:
                return None
            data = resolved.read_bytes()
        except OSError:  # unreadable, locked, or gone since the index was built
            return None
        text = _decode(data)
        return None if text is None else file_lines(text)


def excerpt_for(
    tree: SourceTree, request: dict[str, Any], max_bytes: int = MAX_EXCERPT_BYTES
) -> tuple[dict[str, Any] | None, str | None]:
    """The answer to one request, narrowed around its line to at most `max_bytes`, or (None, why not)."""
    rel = tree.find(str(request.get("path") or ""))
    if rel is None:
        return None, "checkout_too_large" if tree.truncated else "not_found"
    lines = tree.read_lines(rel)
    if lines is None:
        return None, "unreadable"
    line = int(request["line"])
    if line < 1 or line > len(lines):
        return None, "line_past_end"  # the checkout is not the build's source
    start = max(1, int(request["window_start"]))
    end = min(len(lines), int(request["window_end"]))
    window = [text[:MAX_LINE_CHARS] for text in lines[start - 1 : end]]
    # One answer over the dump's budget is refused whole, and one that takes all of it leaves the other frames none:
    # narrow the window around the line to its share.
    while len("\n".join(window).encode("utf-8")) > max_bytes and len(window) > 1:
        if line - start > end - line:
            window.pop(0)
            start += 1
        else:
            window.pop()
            end -= 1
    if len("\n".join(window).encode("utf-8")) > max_bytes:
        return None, "over_share"  # the line alone is over its share
    answer = {"ref_id": request["ref_id"], "start_line": start, "lines": window}
    if len(rel) <= MAX_CLIENT_PATH:
        answer["client_path"] = rel
    return answer, None


@dataclass
class AnswerSummary:
    accepted: list[str] = field(default_factory=list)
    already_answered: list[str] = field(default_factory=list)
    over_budget: list[str] = field(default_factory=list)
    # ref_id -> why no answer was sent (not_found, unreadable, line_past_end, over_share, checkout_too_large)
    unanswered: dict[str, str] = field(default_factory=dict)
    open_requests: int = 0
    # Bytes of the answers the API accepted: what is left of the dump's budget is MAX_EXCERPT_BYTES minus this.
    sent_bytes: int = 0
    error: str | None = None
    fatal: bool = False  # the error is one retrying won't change
    first_request_at: float | None = None  # loop time the first open request was seen (answer_until_done)

    def as_dict(self) -> dict[str, Any]:
        return {
            "open_requests": self.open_requests,
            "accepted": self.accepted,
            "already_answered": self.already_answered,
            "over_budget": self.over_budget,
            "unanswered": self.unanswered,
            **({"error": self.error} if self.error else {}),
        }


# An API answer that retrying won't change: the account or key refuses it, the dump is gone, or the post is malformed.
_FATAL_STATUSES = frozenset({400, 401, 403, 404, 413, 422})


def _is_fatal(exc: Exception) -> bool:
    return isinstance(exc, ApiError) and exc.status in _FATAL_STATUSES


def _size(answer: dict[str, Any]) -> int:
    return len("\n".join(answer["lines"]).encode("utf-8"))


async def answer_open_requests(
    api, dump_id: str, tree: SourceTree, summary: AnswerSummary | None = None, skip: set[str] | None = None
) -> AnswerSummary:
    """Reads the dump's open requests and answers each one the checkout can, in the order asked (the faulting frame
    first), adding what it sends to `summary`: the dump's own record, whose `sent_bytes` is what earlier passes spent
    of its budget. It is counted after each post, so a pass that is cancelled midway still counts what got accepted.
    Run one pass per dump at a time (the server holds a lock per dump): two at once would size their answers against
    the same free bytes.

    What is left of the budget is shared between the answers the checkout has, smallest first, each taking at most an
    even share of what is still free and leaving what it doesn't use to the rest: no answer, a stale one from an
    earlier analysis included, leaves the others nothing, and none is cut more than it must be. `skip` holds ref_ids
    found unanswerable on an earlier pass, so a poll loop does not re-read them; new ones are added to it. The
    checkout is indexed and read in a thread, off the event loop.

    `error` and `fatal` describe this pass: a failed post ends it, keeping what earlier posts got accepted, and the
    caller decides whether to try again (_is_fatal)."""
    summary = AnswerSummary() if summary is None else summary
    summary.error = None
    requests, _ = await api.get_json(f"/api/v1/dumps/{dump_id}/source-requests")
    wanted = [r for r in requests if r.get("state") == "open" and r.get("ref_id") not in (skip or ())]
    summary.open_requests = len(wanted)
    if not wanted:
        return summary
    await asyncio.to_thread(tree.ensure_index)
    free = max(0, MAX_EXCERPT_BYTES - summary.sent_bytes)
    full: dict[str, dict[str, Any]] = {}
    for request in wanted:
        answer, why = await asyncio.to_thread(excerpt_for, tree, request, free)
        if answer is None:
            summary.unanswered[request["ref_id"]] = why
            if skip is not None and why != "over_share":
                skip.add(request["ref_id"])
        else:
            full[request["ref_id"]] = answer
    by_ref = {r["ref_id"]: r for r in wanted}
    if sum(_size(a) for a in full.values()) > free:
        left = len(full)
        for ref in sorted(full, key=lambda ref: _size(full[ref])):
            share = free // left
            if _size(full[ref]) > share:
                narrowed, why = await asyncio.to_thread(excerpt_for, tree, by_ref[ref], share)
                if narrowed is None:
                    summary.unanswered[ref] = why
                    del full[ref]
                    left -= 1
                    continue
                full[ref] = narrowed
            free -= _size(full[ref])
            left -= 1
    answers = [full[r["ref_id"]] for r in wanted if r["ref_id"] in full]
    for i in range(0, len(answers), MAX_ANSWERS_PER_POST):
        batch = answers[i : i + MAX_ANSWERS_PER_POST]
        try:
            result = await api.post_json(f"/api/v1/dumps/{dump_id}/source-excerpts", {"excerpts": batch})
        except (ApiError, httpx.HTTPError) as exc:
            summary.error, summary.fatal = str(exc), _is_fatal(exc)
            break
        accepted = result.get("accepted", [])
        summary.accepted += accepted
        summary.already_answered += result.get("already_answered", [])
        summary.over_budget += result.get("over_budget", [])
        summary.sent_bytes += sum(_size(a) for a in batch if a["ref_id"] in accepted)
    return summary


# The API opens a dump's requests once the debugger has run, which can be long after the upload (queue, worker boot,
# symbols), and then waits at most 600 s for answers (source_wait_seconds). So the answering lasts until the analysis
# is final, at most ANSWER_MAX_SECONDS, and at most ANSWER_WINDOW_SECONDS after the first open request is seen.
ANSWER_WINDOW_SECONDS = 600
ANSWER_MAX_SECONDS = 3600
ANSWER_POLL_SECONDS = 5.0


async def answer_until_done(
    api, dump_id: str, tree: SourceTree, summary: AnswerSummary, max_seconds: float = ANSWER_MAX_SECONDS,
    poll: float | None = None, lock: asyncio.Lock | None = None,
) -> str | None:
    """Answers the dump's source requests on each poll until its analysis is final or the time is up (above), adding
    each pass to `summary`, under `lock` (one pass per dump at a time); returns the last status. Never raises: a
    refusal retrying won't change (snippets off, the dump gone) ends the answering, a passing one (429, 5xx, the
    network) is retried on the next poll, and either is left in `summary.error`, so what was sent is still reported.
    A summary that has seen requests already (a re-upload's) keeps its window."""
    poll = ANSWER_POLL_SECONDS if poll is None else poll
    lock = asyncio.Lock() if lock is None else lock
    skip: set[str] = set()
    deadline = loop_time() + max_seconds
    status = None
    while True:
        if summary.first_request_at is not None:
            deadline = min(deadline, summary.first_request_at + ANSWER_WINDOW_SECONDS)
        try:
            dump, _ = await api.get_json(f"/api/v1/dumps/{dump_id}")
            status = dump.get("status")
            if status not in FINAL_STATUSES:
                async with lock:
                    await answer_open_requests(api, dump_id, tree, summary, skip)
                if summary.open_requests and summary.first_request_at is None:
                    summary.first_request_at = loop_time()
                if summary.fatal:
                    return status
        except (ApiError, httpx.HTTPError) as exc:
            summary.error = str(exc)
            if _is_fatal(exc):
                summary.fatal = True
                return status
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a background task must report, not die silently
            summary.error = f"source answering stopped: {exc!r}"
            return status
        if summary.first_request_at is not None:
            deadline = min(deadline, summary.first_request_at + ANSWER_WINDOW_SECONDS)
        if status in FINAL_STATUSES or loop_time() >= deadline:
            return status
        await asyncio.sleep(min(poll, max(0.0, deadline - loop_time())))


def loop_time() -> float:
    return asyncio.get_running_loop().time()
