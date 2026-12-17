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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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


def _too_broad(path: Path) -> bool:
    """A filesystem root, the home directory or any directory above it (`/home`, `/Users`, `C:\\Users`), or a hidden
    directory (`~/.config`): none is a checkout, and each puts other projects or a user's settings in reach."""
    home = Path(os.path.normcase(Path.home().resolve()))
    norm = Path(os.path.normcase(path))
    return norm == Path(norm.anchor) or home == norm or home.is_relative_to(norm) or any(
        part.startswith(".") for part in path.parts[1:]
    )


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

    def merge(self, other: AnswerSummary) -> None:
        self.accepted += other.accepted
        self.already_answered += other.already_answered
        self.over_budget += other.over_budget
        self.unanswered.update(other.unanswered)
        self.open_requests = other.open_requests
        self.sent_bytes += other.sent_bytes
        self.error = other.error or self.error

    def as_dict(self) -> dict[str, Any]:
        return {
            "open_requests": self.open_requests,
            "accepted": self.accepted,
            "already_answered": self.already_answered,
            "over_budget": self.over_budget,
            "unanswered": self.unanswered,
            **({"error": self.error} if self.error else {}),
        }


async def answer_open_requests(
    api, dump_id: str, tree: SourceTree, skip: set[str] | None = None, sent_bytes: int = 0
) -> AnswerSummary:
    """Reads the dump's open requests and answers each one the checkout can, in the order asked (the faulting frame
    first). What is left of the dump's budget (`sent_bytes` already went on earlier passes) is shared out evenly, so
    no answer, a stale one from an earlier analysis included, leaves the others nothing. `skip` holds ref_ids found
    unanswerable on an earlier pass, so a poll loop does not re-read them; new ones are added to it. The checkout is
    indexed and read in a thread: a large one must not block the server's event loop."""
    requests, _ = await api.get_json(f"/api/v1/dumps/{dump_id}/source-requests")
    summary = AnswerSummary()
    wanted = [r for r in requests if r.get("state") == "open" and r.get("ref_id") not in (skip or ())]
    summary.open_requests = len(wanted)
    if not wanted:
        return summary
    await asyncio.to_thread(tree.ensure_index)
    share = max(0, MAX_EXCERPT_BYTES - sent_bytes) // len(wanted)
    answers = []
    for request in wanted:
        answer, why = await asyncio.to_thread(excerpt_for, tree, request, share)
        if answer is None:
            summary.unanswered[request["ref_id"]] = why
            if skip is not None and why != "over_share":
                skip.add(request["ref_id"])
        else:
            answers.append(answer)
    sizes = {a["ref_id"]: len("\n".join(a["lines"]).encode("utf-8")) for a in answers}
    for i in range(0, len(answers), MAX_ANSWERS_PER_POST):
        result = await api.post_json(
            f"/api/v1/dumps/{dump_id}/source-excerpts", {"excerpts": answers[i : i + MAX_ANSWERS_PER_POST]}
        )
        accepted = result.get("accepted", [])
        summary.accepted += accepted
        summary.already_answered += result.get("already_answered", [])
        summary.over_budget += result.get("over_budget", [])
        summary.sent_bytes += sum(sizes.get(ref, 0) for ref in accepted)
    return summary


# How long to keep answering a dump: the API waits at most 600 s for snippets (source_wait_seconds).
ANSWER_WINDOW_SECONDS = 600
ANSWER_POLL_SECONDS = 5.0


async def answer_until_done(
    api, dump_id: str, tree: SourceTree, summary: AnswerSummary, wait_seconds: float = ANSWER_WINDOW_SECONDS,
    poll: float | None = None,
) -> str | None:
    """Answers the dump's source requests on each poll until its analysis is final or `wait_seconds` run out, adding
    each pass to `summary`; returns the last status. An API refusal (snippets off, say) ends the answering and is
    recorded in `summary.error`, not raised, so what was already sent is still reported."""
    poll = ANSWER_POLL_SECONDS if poll is None else poll
    skip: set[str] = set()
    deadline = loop_time() + wait_seconds
    status = None
    while True:
        try:
            dump, _ = await api.get_json(f"/api/v1/dumps/{dump_id}")
            status = dump.get("status")
            if status not in FINAL_STATUSES:
                summary.merge(await answer_open_requests(api, dump_id, tree, skip, summary.sent_bytes))
        except ApiError as exc:
            summary.error = str(exc)
            return status
        if status in FINAL_STATUSES or loop_time() >= deadline:
            return status
        await asyncio.sleep(min(poll, max(0.0, deadline - loop_time())))


def loop_time() -> float:
    return asyncio.get_running_loop().time()
