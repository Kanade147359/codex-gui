"""Per-task JSONL log files. One JSON object per line:
{"ts", "stream": stdout|stderr|system, "type", "message", "event": parsed codex event or null}
Readers use a byte offset as the cursor, so polling is cheap and incremental.
"""
import json
import os
import re
from pathlib import Path

from .codex_runner import parse_line
from .providers import redact
from .models import now_iso

READ_CHUNK_BYTES = 2 * 1024 * 1024
PAGE_BYTES = 256 * 1024
PAGE_ROWS = 250
PREVIEW_CHARS = 4096


class TaskLog:
    """Append-only writer. Each entry is a single write() so concurrent coroutines never interleave."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._f = open(self.path, "a+b")
        self._first_write = True

    def _write(self, entry: dict, *, original: str | None = None) -> None:
        # After an interrupted write, preserve the fragment as its own raw row.
        prefix = b""
        if self._first_write:
            end = os.fstat(self._f.fileno()).st_size
            if end and os.pread(self._f.fileno(), 1, end - 1) != b"\n":
                prefix = b"\n"
            self._first_write = False
        try:
            line = json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n"
            data = redact(line).encode()
        except (ValueError, RecursionError):
            # A parsed summary can omit IDs and the offending fields. Keep the
            # source text, or an escaped notification when there is no source line.
            if original is None:
                try:
                    original = json.dumps(entry, ensure_ascii=True)
                except (ValueError, RecursionError):
                    original = entry["message"]
            data = redact(json.dumps(dict(ts=entry["ts"], stream=entry["stream"], type="raw",
                                    message=original.encode(errors="backslashreplace").decode(), event=None)) + "\n").encode()
        self._f.write(prefix + data)
        self._f.flush()

    def add_stdout(self, line: str) -> dict:
        """Write one stdout line; returns parse_line()'s result so callers need not parse it twice."""
        parsed = parse_line(line)
        self._write({"ts": now_iso(), "stream": "stdout", **parsed}, original=line.rstrip("\n"))
        return parsed

    def add_event(self, etype: str, message: str, event: dict) -> None:
        """An app-server notification: `etype` is its method (e.g. item/completed/agentMessage)."""
        self._write({"ts": now_iso(), "stream": "stdout", "type": etype, "message": message, "event": event})

    def add_stderr(self, line: str) -> None:
        self._write({"ts": now_iso(), "stream": "stderr", "type": "stderr",
                     "message": line.rstrip("\n"), "event": None})

    def add_system(self, message: str) -> None:
        self._write({"ts": now_iso(), "stream": "system", "type": "system",
                     "message": message, "event": None})

    def close(self) -> None:
        self._f.close()

    @staticmethod
    def note(path: Path, message: str) -> None:
        """One system entry from outside the job that owns the log (O_APPEND writes do not interleave)."""
        log = TaskLog(path)
        try:
            log.add_system(message)
        finally:
            log.close()


def _decode(raw: bytes) -> dict:
    try:
        entry = json.loads(raw)
        if isinstance(entry, dict) and isinstance(entry.get("message"), str):
            # Legacy rows can contain escaped lone surrogates or non-finite floats.
            if re.search(rb"\\u[dD]|NaN|Infinity|[0-9][Ee]\+?[0-9]{3}", raw):
                json.dumps(entry, ensure_ascii=False, allow_nan=False).encode()
            return entry
    except (ValueError, RecursionError):
        pass
    return {"ts": "", "stream": "system", "type": "raw",
            "message": raw[:-1].decode(errors="replace"), "event": None}


def _read(f, start, end, limit, *, preview=False):
    """Read complete lines within the budget, allowing one larger record to make progress."""
    f.seek(start)
    entries = []
    cursor = start
    while cursor < end and len(entries) < limit:
        raw = f.readline(end - cursor)
        if not raw.endswith(b"\n"):
            if entries:
                break
            raw += f.readline()
            if not raw.endswith(b"\n"):
                break
        entry = _decode(raw)
        if preview:
            message = entry["message"]
            clipped = len(message) > PREVIEW_CHARS
            entry = dict(start=cursor, end=cursor + len(raw), ts=entry.get("ts", ""),
                         type=str(entry.get("type", "raw"))[:256], stream=entry.get("stream", "system"),
                         message=message[:PREVIEW_CHARS] + ("…" if clipped else ""),
                         detail=clipped or entry.get("event") is not None)
        entries.append(entry)
        cursor += len(raw)
    return entries, cursor


def read_log(path: Path, offset: int = 0) -> tuple[list[dict], int]:
    """Return (entries, next_offset) for complete lines starting at byte `offset`."""
    try:
        with open(path, "rb") as f:
            return _read(f, offset, offset + READ_CHUNK_BYTES, READ_CHUNK_BYTES)
    except FileNotFoundError:
        return [], offset


def _previous_boundary(f, end, rows=1):
    """Find up to rows line breaks before end, scanning further only for a long line."""
    if rows == 1 and end and os.pread(f.fileno(), 1, end - 1) == b"\n":
        return end
    pos = end
    boundary = None
    while pos:
        start = max(0, pos - PAGE_BYTES)
        f.seek(start)
        block = f.read(pos - start)
        i = len(block)
        for _ in range(rows):
            i = block.rfind(b"\n", 0, i)
            if i < 0:
                if not start:
                    return 0
                break
            boundary = start + i + 1
        if boundary is not None:
            return boundary
        # One record already exceeds the byte budget. Find only its own start.
        rows = 1
        pos = start
    return 0


def log_page(path: Path, view: str, offset: int) -> dict:
    """Task-local, half-open byte ranges. History ends exactly where the displayed page starts."""
    try:
        f = open(path, "rb")
    except FileNotFoundError:
        return dict(entries=[], start=0, offset=0, more=False, reset=bool(offset))
    with f:
        size = os.fstat(f.fileno()).st_size
        if offset > size or (offset and os.pread(f.fileno(), 1, offset - 1) != b"\n"):
            return dict(entries=[], start=0, offset=0, more=False, reset=True)
        if view in ("tail", "older"):
            end = _previous_boundary(f, size) if view == "tail" else offset
            start = _previous_boundary(f, max(0, end - 1), PAGE_ROWS)
        else:
            start, end = offset, min(size, offset + PAGE_BYTES)
        entries, cursor = _read(f, start, end, 1 if view == "entry" else PAGE_ROWS, preview=view != "entry")
        more = cursor < size and cursor < _previous_boundary(f, size)
        return dict(entries=entries, start=start, offset=cursor, more=more, reset=False)
