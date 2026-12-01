"""Small helpers more than one feature needs."""

from typing import Any

from pydantic import ValidationError


def error_fields(error: ValidationError) -> str:
    """The fields that failed, for a log line: never the input, which can be long or hostile."""
    return ", ".join(sorted({".".join(map(str, e["loc"])) or "payload" for e in error.errors()}))


def rows_affected(result: Any) -> int:
    """`rowcount` of a DELETE or UPDATE (SQLAlchemy's `Result` type doesn't declare it)."""
    return int(result.rowcount)
