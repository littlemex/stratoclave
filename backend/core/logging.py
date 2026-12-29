"""
Logging Configuration

Structured logging with structlog
"""
import base64
import hashlib
import json
import logging
import math
import re
import sys
from datetime import datetime, timezone
from typing import Any

import structlog
from structlog.types import EventDict, Processor


#: Field names whose value is never written.
REDACT_KEYS = frozenset({
    "auth_token",
    "token",
    "access_token",
    "id_token",
    "refresh_token",
    "password",
    "secret",
    "api_key",
    "plaintext_key",
    "authorization",
    "aws_secret_access_key",
    "aws_session_token",
    "session_token",
    "client_secret",
    "x-api-key",
    "x_api_key",
    "cookie",
    "set-cookie",
    "bearer",
})


def add_app_context(logger: Any, method_name: str, event_dict: EventDict) -> EventDict:
    """Add application context to log entries"""
    event_dict["app"] = "stratoclave"
    event_dict["component"] = event_dict.get("logger", "unknown")
    return event_dict


def mask_sensitive_data(logger: Any, method_name: str, event_dict: EventDict) -> EventDict:
    """Mask sensitive data in log entries.

    Two levels of masking:
      - ``REDACT_KEYS`` — always replaced with ``***REDACTED***`` regardless
        of value length (tokens, passwords, secrets, API keys).
      - ``PII_KEYS`` — hashed to an 8-char marker (``pii:abcd1234``) so log
        correlation across entries for the same user is still possible
        without storing the original value. `email` is the canonical PII
        field; extend this set when new user-level identifiers are added.
    """
    import hashlib

    PII_KEYS = {"email", "user_email", "actor_email"}

    def _pii_marker(value: str) -> str:
        digest = hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()[:8]
        return f"pii:{digest}"

    for key in list(event_dict.keys()):
        lowered = key.lower()
        if lowered in REDACT_KEYS:
            event_dict[key] = "***REDACTED***"
            continue
        if lowered in PII_KEYS:
            value = event_dict[key]
            if isinstance(value, str) and value:
                event_dict[key] = _pii_marker(value)
            continue
        if isinstance(event_dict[key], str) and len(event_dict[key]) > 100:
            # Mask long strings that might carry an embedded token.
            if any(s in lowered for s in ["token", "key", "auth"]):
                event_dict[key] = f"{event_dict[key][:10]}...***REDACTED***"

    return event_dict


#: Third-party loggers whose DEBUG output is the wire, not a message this gateway
#: composed. `botocore` at DEBUG prints every request and response body it exchanges
#: with DynamoDB verbatim, so a `development` deployment was putting whole rows from the
#: users, tenants, user-tenants and permissions tables into a log group retained for
#: ninety days — including email addresses, which is the plaintext this project's clause
#: C12.4 forbids. `mask_sensitive_data` cannot help: the address is inside a serialised
#: body in the message position, which is the same blind spot the audit writer had.
#:
#: They are floored at INFO in EVERY environment rather than only in production. The
#: development default exists to make this gateway's own logs verbose, and a third-party
#: library's wire dump is not this gateway's log. An operator who genuinely wants a
#: botocore trace can raise it deliberately after `setup_logging` has run.
NOISY_THIRD_PARTY_LOGGERS: tuple[str, ...] = (
    "botocore",
    "boto3",
    "boto3.resources",
    "urllib3",
    "s3transfer",
)

#: The floor those loggers are held at. WARNING would also stop the leak, but INFO keeps
#: a retry or a throttle visible, which is operationally useful and carries no body.
THIRD_PARTY_LOG_FLOOR = logging.INFO


def _floor_third_party_loggers() -> None:
    """Stop a third-party library's DEBUG wire dump reaching the log sink.

    Called after `basicConfig`, because `basicConfig` sets the ROOT level and these
    loggers inherit it. Setting each one explicitly overrides that inheritance without
    touching the level this gateway's own loggers run at.
    """
    for name in NOISY_THIRD_PARTY_LOGGERS:
        logger = logging.getLogger(name)
        if logger.level == logging.NOTSET or logger.level < THIRD_PARTY_LOG_FLOOR:
            logger.setLevel(THIRD_PARTY_LOG_FLOOR)


#: What every `LogRecord` carries; anything else on one came from `extra=`.
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
# Bounded quantifiers: unbounded ones make this quadratic on long input (the
# same pattern as `mvp.authz._EMAIL_RE`).
# `\w` covers non-ASCII letters, so such an address is hashed whole.
_ADDRESS = re.compile(
    r"[\w.%+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){0,20}\.[^\W\d_]{2,24}"
)
# The credential after "Bearer", also URL-encoded. No upper bound, so no tail is
# left; a single class after the separator cannot backtrack badly.
_BEARER = re.compile(r"(?i)\bbearer(?:\s+|%20|\+)([A-Za-z0-9._~+/=%-]{8,})")
# `x-api-key: value`, `ANTHROPIC_API_KEY=value` and the like written inside a
# message, also in JSON that was escaped into a string.
_KEY_IN_TEXT = re.compile(
    r"(?i)((?:api[-_]?key|secret[-_]access[-_]key|session[-_]token|client[-_]secret)"
    r"[\\\"']{0,4}\s{0,8}(?:[:=]|%3D|%3A)\s{0,8}(?:b(?=[\\\"']))?[\\\"']{0,4})"
    r"[^\s\\\"',;&]{8,}")
# A password of any length, after `=` or as a quoted field: "password: ..." alone
# is as often a sentence about passwords.
_PASSWORD_IN_TEXT = re.compile(
    r"(?i)((?:password|passwd)(?:[\\\"']{0,4}\s{0,8}(?:=|%3D)\s{0,8}[\\\"']{0,4}"
    r"|[\\\"']{1,4}\s{0,8}:\s{0,8}b?[\\\"']{1,4}))[^\s\\\"',;&]+")
# "Basic <base64 of user:password>"; the decoding is what tells it from prose.
_BASIC = re.compile(r"(?i)\bbasic(?:\s+|%20|\+)([A-Za-z0-9+/]{8,}={0,2})")
# Words that follow "bearer" in prose. Anything else is taken for a credential.
_BEARER_PROSE = frozenset(
    {"authentication", "authorization", "credential", "credentials", "token-based"})
# The password of a URL with credentials, so the host is not hashed with it.
_URL_PASSWORD = re.compile(r"(://[^/\s:@]{0,256}:)[^/\s@]{1,256}@")
_MAX_DEPTH = 8
_PII_FIELDS = ("email", "user_email", "actor_email")


def _redact_bearer(match: re.Match) -> str:
    token = match[1]
    if token.rstrip(".").lower() in _BEARER_PROSE:
        return match[0]
    return "Bearer ***REDACTED***"


def _redact_basic(match: re.Match) -> str:
    token = match[1]
    try:
        decoded = base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
    except ValueError:
        return match[0]
    return "Basic ***REDACTED***" if b":" in decoded else match[0]


def _scrub(text: str) -> str:
    text = _BEARER.sub(_redact_bearer, text)
    text = _BASIC.sub(_redact_basic, text)
    text = _KEY_IN_TEXT.sub(r"\1***REDACTED***", text)
    text = _PASSWORD_IN_TEXT.sub(r"\1***REDACTED***", text)
    text = _URL_PASSWORD.sub(r"\1***REDACTED***@", text)
    return _ADDRESS.sub(
        lambda m: "pii:" + hashlib.sha256(m[0].encode("utf-8", "ignore")).hexdigest()[:8],
        text)


def _name(key: Any) -> str:
    return key.decode("utf-8", "replace") if isinstance(key, bytes) else str(key)


def _clean(value: Any, depth: int = 0) -> Any:
    """`value` as something `json.dumps` takes, with addresses hashed and secret
    fields redacted. Done on the values, before serialising: scrubbing the line
    would also eat the letter of an escape such as `\\n` before an address."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if depth >= _MAX_DEPTH:
        return "<truncated>"
    try:
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", "replace")
        if isinstance(value, str):
            return _scrub(value)
        if isinstance(value, dict):
            return {
                _scrub(_name(k)): "***REDACTED***" if _name(k).lower() in REDACT_KEYS
                else _clean(v, depth + 1)
                for k, v in value.items()
            }
        # A header as a `(name, value)` pair.
        if (isinstance(value, (list, tuple)) and len(value) == 2
                and isinstance(value[0], (str, bytes))
                and _name(value[0]).lower() in REDACT_KEYS):
            return [_name(value[0]), "***REDACTED***"]
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_clean(v, depth + 1) for v in value]
        return _scrub(str(value))
    except Exception:  # noqa: BLE001 — a log line must not fail its caller.
        return "<unprintable>"


class _ExtraFieldsFormatter(logging.Formatter):
    """Renders `extra=` fields of stdlib loggers, which "%(message)s" drops.

    A record without them, which includes everything structlog already rendered,
    is passed through unchanged."""

    def format(self, record: logging.LogRecord) -> str:
        extras = {k: v for k, v in vars(record).items() if k not in _RECORD_ATTRS}
        if not extras:
            return super().format(record)
        try:
            return self._render(record, extras)
        except Exception:  # noqa: BLE001 — a log line must not fail its caller.
            try:
                name = _scrub(str(record.msg))
            except Exception:  # noqa: BLE001
                name = "<unprintable>"
            return json.dumps({"event": name, "logger": record.name,
                               "error": "log_fields_unrenderable"})

    def _render(self, record: logging.LogRecord, extras: dict) -> str:
        if "event" in extras:
            extras["field_event"] = extras.pop("event")
        event = {
            **extras,
            "event": record.getMessage(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
        }
        if record.exc_info:
            event["exception"] = self.formatException(record.exc_info)
        # A top-level address field is left to `mask_sensitive_data`, so that its
        # marker matches the one structlog lines carry.
        event = {_scrub(str(k)): v if str(k).lower() in _PII_FIELDS and isinstance(v, str)
                 else _clean(v)
                 for k, v in event.items()}
        event = mask_sensitive_data(None, record.levelname.lower(), event)
        return json.dumps(add_app_context(None, "", event), default=str)


def _render_extra_fields() -> None:
    for handler in logging.getLogger().handlers:
        # Only the handler `basicConfig` made here; another's format is its own.
        if getattr(handler.formatter, "_fmt", None) == "%(message)s":
            handler.setFormatter(_ExtraFieldsFormatter("%(message)s"))


def setup_logging(environment: str = "development") -> None:
    """
    Setup structured logging

    Args:
        environment: "development" or "production"
    """
    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        add_app_context,
        mask_sensitive_data,
    ]

    # A logger caches the processor LIST it was first used with
    # (`cache_logger_on_first_use`). Installing a new list would leave every such
    # logger on the old one, so a reconfiguration refills the same list (#355).
    processors: list[Processor] = (
        structlog.get_config()["processors"] if structlog.is_configured() else []
    )
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if environment == "production"
        else structlog.dev.ConsoleRenderer(colors=True)
    )
    processors[:] = shared_processors + [
        structlog.processors.format_exc_info,
        renderer,
    ]

    if environment == "production":
        # JSON output for production
        structlog.configure(
            processors=processors,
            wrapper_class=structlog.stdlib.BoundLogger,
            context_class=dict,
            logger_factory=structlog.stdlib.LoggerFactory(),
            cache_logger_on_first_use=True,
        )

        # Configure stdlib logging for JSON output
        logging.basicConfig(
            format="%(message)s",
            stream=sys.stdout,
            level=logging.INFO,
        )
        # basicConfig does nothing when the root logger already has a handler
        # (a server or test harness that configured logging first), so the
        # level is set explicitly: INFO events are the operator's signals.
        logging.getLogger().setLevel(logging.INFO)
        _floor_third_party_loggers()
        _render_extra_fields()
    else:
        # Console output for development
        structlog.configure(
            processors=processors,
            wrapper_class=structlog.stdlib.BoundLogger,
            context_class=dict,
            logger_factory=structlog.stdlib.LoggerFactory(),
            cache_logger_on_first_use=True,
        )

        # Configure stdlib logging for console output
        logging.basicConfig(
            format="%(message)s",
            stream=sys.stdout,
            level=logging.DEBUG,
        )
        _floor_third_party_loggers()
        _render_extra_fields()


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """
    Get a structured logger

    Args:
        name: Logger name (usually __name__)

    Returns:
        Configured structlog logger
    """
    return structlog.get_logger(name)
