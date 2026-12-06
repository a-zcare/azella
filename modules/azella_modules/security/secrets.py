"""Detect and redact secrets before they reach logs, memory or AI providers."""
from __future__ import annotations

import logging
import re

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('private_key', re.compile(r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]+?-----END (?:[A-Z ]+ )?PRIVATE KEY-----')),
    ('openai_key', re.compile(r'\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}')),
    ('github_token', re.compile(r'\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})')),
    ('google_key', re.compile(r'\bAIza[0-9A-Za-z_\-]{30,}')),
    ('slack_token', re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{10,}')),
    ('aws_key', re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b')),
    ('telegram_token', re.compile(r'\b\d{6,12}:[A-Za-z0-9_\-]{35}\b')),
    ('jwt', re.compile(r'\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}')),
    ('bearer', re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._\-~+/]{16,}=*')),
    ('url_credentials', re.compile(r'(?i)\b[a-z][a-z0-9+.\-]*://[^\s:/@]+:[^\s@/]+@')),
    ('assignment', re.compile(r'(?i)\b(?:password|passwd|pwd|passphrase|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|пароль|parole)\s*[:=]\s*\S{4,}')),
]

_CARD = re.compile(r'\b(?:\d[ -]?){13,19}\b')


def _luhn(number: str) -> bool:
    digits = [int(c) for c in number if c.isdigit()]
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def find_secrets(text: str) -> list[str]:
    """Return the kinds of secrets found in ``text`` (empty when clean)."""
    if not text:
        return []
    kinds = [name for name, pattern in _PATTERNS if pattern.search(text)]
    if any(_luhn(m.group()) for m in _CARD.finditer(text)):
        kinds.append('payment_card')
    return kinds


def redact(text: str) -> str:
    if not text:
        return text
    for name, pattern in _PATTERNS:
        text = pattern.sub(f'[REDACTED:{name}]', text)
    return _CARD.sub(lambda m: '[REDACTED:payment_card]' if _luhn(m.group()) else m.group(), text)


class RedactingFilter(logging.Filter):
    """Logging filter that redacts secrets from formatted messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, ()
        return True


def install_log_redaction(logger: logging.Logger | None = None) -> None:
    target = logger or logging.getLogger()
    if not any(isinstance(f, RedactingFilter) for f in target.filters):
        target.addFilter(RedactingFilter())
    for handler in target.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
