"""Structured JSON logging with request correlation IDs and secret redaction (F-24)."""

from contextvars import ContextVar, Token
from datetime import datetime, timezone
import json
import logging
import re
import sys
from typing import Any
import uuid

_REQUEST_ID_VAR: ContextVar[str | None] = ContextVar("twiggy_request_id", default=None)
_VALID_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_SENSITIVE_KEY_EXACT: frozenset[str] = frozenset(
    {
        "authorization",
        "password",
        "password_hash",
        "jwt_secret",
        "secret",
        "api_key",
        "gemini_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "cookie",
        "set-cookie",
        "access_token",
        "refresh_token",
        "token",
        "bearer",
        "redis_password",
        "postgres_password",
        "backup_encryption_key",
    }
)
_SAFE_TELEMETRY_KEYS: frozenset[str] = frozenset(
    {"input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"}
)

_LOG_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\bAQ\.[A-Za-z0-9\-_]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{16,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z\-_]{12,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\.[0-9A-Za-z\-_]+\b"),
    re.compile(r"(?i)(postgresql(?:\+asyncpg)?://[^:\s/@]+:)([^@\s]+)(@)"),
    re.compile(r"(?i)(rediss?://[^:\s/@]*:)([^@\s]+)(@)"),
    re.compile(r"(?i)([?&](?:api_?key|key|access_token|token|secret)=)([^&\s\"']+)()"),
    re.compile(
        r"(?i)((?:x-goog-api-key|x-api-key|api_?key)\s*[:=]\s*[\"']?)([A-Za-z0-9\-._~+/=]{12,})([\"']?)"
    ),
)


def sanitize_request_id(raw: str | None) -> str:
    """Accept safe client X-Request-Id or generate a fresh UUID hex correlation ID."""
    if raw:
        cleaned = raw.strip()
        if _VALID_REQUEST_ID_RE.match(cleaned):
            return cleaned
    return uuid.uuid4().hex


def set_request_id(request_id: str) -> Token[str | None]:
    return _REQUEST_ID_VAR.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _REQUEST_ID_VAR.reset(token)


def get_request_id() -> str | None:
    return _REQUEST_ID_VAR.get()


def redact_log_text(text: str) -> str:
    """Scrub Bearer tokens, JWTs, API keys, and DB/Redis URL passwords from log text."""
    redacted = text
    for pattern in _LOG_SECRET_PATTERNS:
        if pattern.groups == 3:
            redacted = pattern.sub(r"\1[REDACTED]\3", redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _redact_value(value: Any, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_log_text(value)
    if depth >= 4:
        return redact_log_text(str(value))
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            lowered = key_str.lower()
            if lowered not in _SAFE_TELEMETRY_KEYS and (
                lowered in _SENSITIVE_KEY_EXACT
                or any(
                    marker in lowered
                    for marker in ("password", "secret", "api_key", "authorization", "cookie")
                )
            ):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = _redact_value(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, depth=depth + 1) for item in value]
    return redact_log_text(str(value))


class JsonLogFormatter(logging.Formatter):
    """Emit secret-redacted structured JSON log lines with request correlation IDs."""

    _STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys())

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_log_text(record.getMessage()),
        }
        req_id = get_request_id()
        if req_id:
            payload["request_id"] = req_id

        for key, value in record.__dict__.items():
            if key not in self._STANDARD_ATTRS and not key.startswith("_"):
                lowered = key.lower()
                if lowered not in _SAFE_TELEMETRY_KEYS and (
                    lowered in _SENSITIVE_KEY_EXACT
                    or any(
                        marker in lowered
                        for marker in ("password", "secret", "api_key", "authorization", "cookie")
                    )
                ):
                    payload[key] = "[REDACTED]"
                else:
                    payload[key] = _redact_value(value)

        if record.exc_info:
            payload["exception"] = redact_log_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


def configure_logging(level_name: str = "INFO") -> None:
    """Configure root logger with structured, secret-redacted JSON output."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(level)
