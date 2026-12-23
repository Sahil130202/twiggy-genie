"""Incremental W3C Server-Sent Events parser for the real `/api/chat/stream` contract."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

SUPPORTED_EVENTS: tuple[str, ...] = (
    "token",
    "tool_call",
    "tool_result",
    "cart_updated",
    "confirmation_required",
    "order_placed",
    "usage_summary",
    "error",
    "done",
)


@dataclass(frozen=True)
class SSEEvent:
    event: str
    data: dict[str, Any]


class SSEParser:
    """Handles partial chunks, multiple events per chunk, CRLF/LF, and malformed JSON."""

    def __init__(self) -> None:
        self._buf = ""
        self.parse_errors: list[str] = []

    def feed(self, chunk: str) -> list[SSEEvent]:
        self._buf += chunk
        norm = self._buf.replace("\r\n", "\n")
        blocks = norm.split("\n\n")
        self._buf = blocks.pop()
        out: list[SSEEvent] = []
        for block in blocks:
            ev = self._parse_block(block)
            if ev is not None:
                out.append(ev)
        return out

    def flush(self) -> list[SSEEvent]:
        rest, self._buf = self._buf, ""
        if not rest.strip():
            return []
        ev = self._parse_block(rest.replace("\r\n", "\n"))
        return [ev] if ev else []

    def _parse_block(self, block: str) -> SSEEvent | None:
        name = "message"
        data_lines: list[str] = []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                name = value.strip() or "message"
            elif field == "data":
                data_lines.append(value)
        if not data_lines:
            return None
        raw = "\n".join(data_lines)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            self.parse_errors.append(f"malformed JSON in '{name}' event")
            return None
        return SSEEvent(name, parsed if isinstance(parsed, dict) else {"value": parsed})


def parse_sse_text(text: str) -> tuple[list[SSEEvent], list[str]]:
    p = SSEParser()
    events = p.feed(text) + p.flush()
    return events, p.parse_errors
