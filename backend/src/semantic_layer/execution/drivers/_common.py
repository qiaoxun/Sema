from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from typing import Any


async def maybe_await(value: Any) -> Any:
    """Await a value if it is awaitable, otherwise return it directly."""
    if inspect.isawaitable(value):
        return await value
    return value


def rows_to_dicts(description: Any, rows: Sequence[Any]) -> list[dict[str, Any]]:
    """Convert cursor rows and column descriptions into plain dictionaries."""
    if not rows:
        return []
    columns = [
        str(getattr(col, "name", col[0]))
        for col in (description or ())
    ]
    result: list[dict[str, Any]] = []
    for row in rows:
        if isinstance(row, Mapping):
            result.append(dict(row))
        elif columns:
            result.append(dict(zip(columns, row, strict=False)))
        else:
            raise TypeError("Cursor rows must be mappings or have column descriptions")
    return result
