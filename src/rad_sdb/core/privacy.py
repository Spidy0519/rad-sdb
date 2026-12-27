"""Deterministic PII masking before any sample rows or summaries reach cloud AI providers."""

from __future__ import annotations

import re
from typing import Any

_SENSITIVE_COL_TOKENS = (
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "token",
    "ssn",
    "social_security",
    "aadhaar",
    "aadhar",
    "pan_no",
    "pan_number",
    "passport",
    "credit_card",
    "card_number",
    "cvv",
    "iban",
    "bank_account",
    "ac_number",
    "account_number",
    "ifsc",
    "email",
    "e_mail",
    "phone",
    "mobile",
    "contact_no",
    "address",
    "dob",
    "date_of_birth",
    "birth_date",
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s\-]?)?(?:\(?\d{3}\)?[\s\-]?)\d{3}[\s\-]?\d{4}(?!\d)")
_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{20,}|gsk_[A-Za-z0-9]{16,})\b")


def is_sensitive_column(column_name: str) -> bool:
    low = (column_name or "").strip().lower()
    if low == "pan":
        return True
    return any(tok in low for tok in _SENSITIVE_COL_TOKENS)


def mask_value(value: Any, *, column_name: str = "") -> Any:
    """Mask PII values conservatively before sending sample rows to external AI providers."""
    if value is None:
        return None
    if column_name and is_sensitive_column(column_name):
        return "[REDACTED_PII]"
    if not isinstance(value, str):
        return value
    text = value
    text = _TOKEN_RE.sub("[REDACTED_SECRET]", text)
    text = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    text = _SSN_RE.sub("[REDACTED_SSN]", text)
    text = _CARD_RE.sub("[REDACTED_CARD]", text)
    text = _PHONE_RE.sub("[REDACTED_PHONE]", text)
    return text


def mask_rows_for_ai(
    columns: list[str] | tuple[str, ...],
    rows: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return masked row copies and the list of columns redacted due to sensitive names."""
    masked_cols = [c for c in columns if is_sensitive_column(c)]
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append({c: mask_value(row.get(c), column_name=c) for c in columns})
    return out, masked_cols
