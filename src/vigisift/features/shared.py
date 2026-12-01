"""Small helpers more than one feature needs."""

from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import CursorResult


def error_fields(error: ValidationError) -> str:
    """The fields that failed, for a log line: never the input, which can be long or hostile."""
    return ", ".join(sorted({".".join(map(str, e["loc"])) or "payload" for e in error.errors()}))


def rows_affected(result: Any) -> int:
    """`rowcount` of a DELETE or UPDATE: `session.execute` is typed as a plain `Result`."""
    return cast(CursorResult[Any], result).rowcount
