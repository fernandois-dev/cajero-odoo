"""Planilla de ventas diarias (Google Sheets): identificación de la planilla configurada."""

from __future__ import annotations

import re

_ID = r"[A-Za-z0-9_-]{25,}"


def parse_sheet_id(text: str) -> str | None:
    """Código de la planilla desde el enlace completo o el código suelto; None si no es válido."""
    text = (text or "").strip()
    match = re.search(rf"/spreadsheets/(?:u/\d+/)?d/({_ID})", text) or re.fullmatch(rf"({_ID})", text)
    return match.group(1) if match else None


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit"
