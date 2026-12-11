"""Credentials out of what Lambda hears, says and keeps (from Lambda by
ATJ's ``redact.py``): the first protection is that Claude has no way to
reach a secret (its tools are a fixed registry, :mod:`.actions`); this is
the second, for one that arrives another way (pasted in the chat, echoed in
an error). :func:`scrub` replaces the values of the keys this process holds
and anything shaped like a well-known credential. A best effort at known
shapes, not a proof.
"""
from __future__ import annotations

import os
import re
from typing import Any

MARK = "[redacted]"
MIN_LENGTH = 12
SECRET_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DATABENTO_API_KEY",
                "databento_api_key")
_SHAPES = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    r"|\bsk-ant-[\w-]{8,}"
    r"|\b(?:sk|rk|pk)_(?:live|test)_\w{8,}"
    r"|\bgh[pousr]_\w{20,}"
    r"|\bgithub_pat_\w{20,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bdb-[A-Za-z0-9]{20,}"
    r"|\b0x[0-9a-fA-F]{64}\b"
    r"|\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}",
    re.S,
)
_URL_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)[^/\s@]+(@)", re.I)
_IMAGE = re.compile(r"!\[[^\]]*\](?:\([^)]*\)|\[[^\]]*\])")


def scrub(text: str) -> str:
    if not text:
        return text
    values = {(os.environ.get(n) or "").strip() for n in SECRET_NAMES}
    for v in sorted((v for v in values if len(v) >= MIN_LENGTH), key=len, reverse=True):
        text = text.replace(v, MARK)
    return _URL_PASSWORD.sub(rf"\1{MARK}\2", _SHAPES.sub(MARK, text))


def deep(value: Any) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {k: deep(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [deep(v) for v in value]
    return value


def reply(text: str) -> str:
    """What Claude wrote, fit for the chat: scrubbed, no image to load."""
    return scrub(_IMAGE.sub("", text or ""))
