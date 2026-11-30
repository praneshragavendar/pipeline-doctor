"""Reading a build log and pulling out the lines that matter."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from pipelinedoctor import redact

# Very large logs are cut to their last MAX_LOG_BYTES (failures are usually near the end),
# and very long lines are shortened, so scanning stays fast and memory stays bounded.
MAX_LOG_BYTES = 20 * 1024 * 1024
MAX_LINE_CHARS = 4000

# Words that usually appear on lines describing a failure.
ERROR_HINTS = re.compile(
    r"(error|fail|failed|failure|exception|fatal|denied|refused|"
    r"not found|cannot|could not|unable|timed out|killed|conflict)",
    re.IGNORECASE,
)

# ANSI colour codes that CI tools add to logs (e.g. "\x1b[31m").
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class LogReadError(Exception):
    """Raised when the log file cannot be read."""


@dataclass
class LogData:
    text: str  # already redacted
    notes: List[str] = field(default_factory=list)  # what was cut, so reports can say so


def load_log(path: str) -> LogData:
    """Read, bound and redact a log. Every diagnosis starts here.

    If redaction fails, nothing is returned (fail closed): an unredacted log must never reach
    an LLM prompt or a report.
    """
    notes: List[str] = []
    text = read_log(path, notes)
    lines = text.split("\n")
    long_lines = sum(len(line) > MAX_LINE_CHARS for line in lines)
    if long_lines:
        lines = [line[:MAX_LINE_CHARS] for line in lines]
        notes.append(f"{long_lines} very long line(s) were shortened to {MAX_LINE_CHARS} characters.")
        text = "\n".join(lines)
    try:
        text = redact.redact(text)
    except Exception as exc:
        raise LogReadError(f"Could not redact secrets in '{path}' ({exc}); not analysing it.") from exc
    return LogData(text, notes)


def read_log(path: str, notes: List[str] = None) -> str:
    """Read a log file as text, whatever OS or encoding it came from (not redacted)."""
    log_path = Path(path)
    if not log_path.is_file():
        raise LogReadError(
            f"Log file not found: '{path}'. "
            "Fix hint: check the path, or pass the file with --log <path>."
        )
    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as f:
            if size > MAX_LOG_BYTES:
                start = size - MAX_LOG_BYTES
                f.seek(start + (start % 2))  # stay on an even byte for UTF-16 logs
                raw = f.read()
                raw = raw[raw.find(b"\n") + 1:] or raw  # drop the partial first line
                if notes is not None:
                    notes.append(f"Log was truncated: only the last {MAX_LOG_BYTES // (1024 * 1024) or 1} MB "
                                 f"of {size:,} bytes were analysed.")
            else:
                raw = f.read()
    except OSError as exc:
        raise LogReadError(f"Could not read '{path}': {exc}") from exc

    # Logs from Windows agents are sometimes UTF-16 or cp1252; never crash on decoding.
    for encoding in ("utf-8", "utf-16", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")

    # Normalise Windows line endings and strip colour codes.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return ANSI_ESCAPE.sub("", text)


def error_lines(text: str, limit: int = 40) -> List[str]:
    """Return the lines that look like errors (first `limit` of them)."""
    lines = [line.strip() for line in text.splitlines()]
    return [line for line in lines if line and ERROR_HINTS.search(line)][:limit]


def tail(text: str, count: int = 30) -> List[str]:
    """Return the last `count` non-empty lines (failures are usually at the end)."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return lines[-count:]
