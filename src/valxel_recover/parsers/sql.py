"""Tables named in SQL text: queries embedded in code, and migrations."""

from __future__ import annotations

import re

_TABLE_REF = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|TABLE(?:\s+IF\s+(?:NOT\s+)?EXISTS)?)\s+([`\"\[]?[A-Za-z_][\w.]*[`\"\]]?)",
    re.IGNORECASE,
)
_CREATE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([`\"\[]?[A-Za-z_][\w.]*[`\"\]]?)",
    re.IGNORECASE,
)
_SQL_HINT = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|CREATE)\b", re.IGNORECASE)
_NOT_TABLES = {"select", "set", "where", "values", "lateral", "unnest", "dual"}


def _clean(name: str) -> str:
    return name.strip('`"[]').lower()


def tables_in(sql: str) -> list[str]:
    """Tables a query reads or writes, in order of first mention. Empty when the text isn't SQL."""
    if not _SQL_HINT.search(sql):
        return []
    seen: list[str] = []
    for m in _TABLE_REF.finditer(sql):
        name = _clean(m.group(1))
        if name and name not in _NOT_TABLES and name not in seen:
            seen.append(name)
    return seen


def created_tables(sql: str) -> list[tuple[str, int]]:
    """Tables a migration creates, with the line each CREATE TABLE starts on."""
    out = []
    for m in _CREATE.finditer(sql):
        out.append((_clean(m.group(1)), sql.count("\n", 0, m.start()) + 1))
    return out
