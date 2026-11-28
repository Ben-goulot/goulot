"""Redaction of secrets in log lines and error messages (docs/SECURITY.md, threats 12 and 19)."""

from __future__ import annotations

import logging
import re
import threading
import traceback
from types import TracebackType

REDACTED = "[expurgé]"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), REDACTED),
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}\b"), REDACTED),  # Telegram bot token
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), REDACTED),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), REDACTED),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+|basic\s+)?[^\s,;\"']+"), r"\1" + REDACTED),
    (re.compile(r"(?i)(x-api-key\s*[:=]\s*)[^\s,;\"']+"), r"\1" + REDACTED),
    (re.compile(r"(?i)(ocp-apim-subscription-key\s*[:=]\s*)[^\s,;\"']+"), r"\1" + REDACTED),
    (re.compile(r"(?i)([\"']?(?:password|passwd|mot_de_passe|secret|token)[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'&]+"),
     r"\1" + REDACTED),
    (re.compile(r"(?i)([?&](?:api_key|apikey|key|token|access_token|registrationkey)=)[^&\s#\"']+"), r"\1" + REDACTED),
    (re.compile(r"(?i)(/api/area/csv/)[^/\s]+"), r"\1" + REDACTED),  # NASA FIRMS key in the path
)

_known_secrets: set[str] = set()
_lock = threading.Lock()


def register_secret(value: str) -> None:
    """Remember a secret value loaded at runtime so that it is redacted wherever it appears."""
    if len(value) >= 8:
        with _lock:
            _known_secrets.add(value)


def redact(text: str) -> str:
    with _lock:
        known = sorted(_known_secrets, key=len, reverse=True)
    for value in known:
        if value in text:
            text = text.replace(value, REDACTED)
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


MAX_CHAIN = 5


def bare_traceback(exc_info: tuple[type[BaseException], BaseException, TracebackType | None]
                   | tuple[None, None, None]) -> str:
    """Where an error happened, never what it said: the type of each exception of the chain and, for each frame,
    the file, line and function. An exception's message may carry a private value (a site of Ma chaîne is known by
    an identifier made from its supplier's name; a `KeyError` prints it), which redaction cannot recognize
    (audit 2026-11, S-08)."""
    _, exc, _ = exc_info
    parts: list[str] = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen and len(parts) < MAX_CHAIN:
        seen.add(id(exc))
        frames = [f"  {f.filename}:{f.lineno} in {f.name}" for f in traceback.extract_tb(exc.__traceback__)]
        parts.append("\n".join(["Traceback (message not logged):", *frames, type(exc).__qualname__]))
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n-- raised while handling --\n".join(reversed(parts))


class RedactingFormatter(logging.Formatter):
    """Formats the full record (message, arguments, traceback reduced to its frames), then redacts the result."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))

    def formatException(
            self, ei: tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None]
    ) -> str:
        return bare_traceback(ei)
