"""Recognize redaction placeholders and credential-like capture text."""

import re

_CREDENTIAL_TEXT = re.compile(
    r"://|^\s*(?:basic|bearer)\s+|\b(?:password|passwd|token|secret)\s*=|-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_REDACTED = re.compile(r"\[redacted(?: [1-9][0-9]*)?\]")


def _is_redaction_placeholder(value: object) -> bool:
    return isinstance(value, str) and _REDACTED.fullmatch(value) is not None


def _redact_credential_text(value: str) -> str:
    """Mask credential-like text while preserving existing redaction placeholders."""
    return "[redacted]" if _CREDENTIAL_TEXT.search(value) else value


def _is_opaque_capture_text(value: object) -> bool:
    return isinstance(value, str) and bool(_REDACTED.fullmatch(value) or _CREDENTIAL_TEXT.search(value))
