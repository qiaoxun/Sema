from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from semantic_layer.auth.cls import MaskStrategy, mask_value

MAX_PAYLOAD_BYTES = 65_536
MAX_CELL_CHARS = 8_192
TRUNCATION_SUFFIX = "...[truncated]"


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _row_bytes(row: Mapping[str, Any]) -> int:
    """Return the UTF-8 JSON size used by the payload budget."""
    return len(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _truncate_string_to_fit(
    row: Mapping[str, Any], key: str, value: str, max_bytes: int
) -> str | None:
    suffix = TRUNCATION_SUFFIX
    upper = min(len(value), MAX_CELL_CHARS)
    if _row_bytes({**row, key: ""}) > max_bytes:
        return None
    low, high = 0, upper
    best = ""
    while low <= high:
        length = (low + high) // 2
        candidate = value[:length]
        if length < len(value):
            candidate = (
                value[: max(0, length - len(suffix))] + suffix
                if length >= len(suffix)
                else value[:length]
            )
        if _row_bytes({**row, key: candidate}) <= max_bytes:
            best = candidate
            low = length + 1
        else:
            high = length - 1
    return best or None


def _fit_row_to_budget(row: Mapping[str, Any], max_bytes: int) -> dict[str, Any]:
    """Keep as many ordered cells as possible while staying within the byte budget."""
    fitted: dict[str, Any] = {}
    for key, value in row.items():
        candidate = {**fitted, key: value}
        if _row_bytes(candidate) <= max_bytes:
            fitted[key] = value
            continue
        if isinstance(value, str):
            shortened = _truncate_string_to_fit(fitted, key, value, max_bytes)
            if shortened is not None and _row_bytes({**fitted, key: shortened}) <= max_bytes:
                fitted[key] = shortened
    return fitted


@dataclass(frozen=True, slots=True)
class ResultFormatter:
    """Convert database rows to bounded, deterministic JSON-safe output."""

    effective_limit: int
    max_payload_bytes: int = MAX_PAYLOAD_BYTES

    def __post_init__(self) -> None:
        if self.effective_limit < 1:
            raise ValueError("effective_limit must be >= 1")
        if not 1 <= self.max_payload_bytes <= MAX_PAYLOAD_BYTES:
            raise ValueError(
                f"max_payload_bytes must be between 1 and {MAX_PAYLOAD_BYTES}"
            )

    def format(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        mask_strategies: Mapping[str, MaskStrategy] | None = None,
    ) -> dict[str, Any]:
        output: list[dict[str, Any]] = []
        used_bytes = 0
        is_truncated = False
        reason: str | None = None

        for index, raw_row in enumerate(rows):
            if index >= self.effective_limit:
                is_truncated = True
                reason = "ROW_LIMIT"
                break
            row = _json_value(raw_row)
            if not isinstance(row, dict):
                raise TypeError("result rows must be mappings")
            if mask_strategies:
                for col_name, strategy in mask_strategies.items():
                    if col_name in row:
                        row[col_name] = mask_value(row[col_name], strategy)
            row_size = _row_bytes(row)
            if used_bytes + row_size > self.max_payload_bytes:
                if not output:
                    row = _fit_row_to_budget(row, self.max_payload_bytes)
                    row_size = _row_bytes(row)
                    if row_size <= self.max_payload_bytes and row:
                        output.append(row)
                        used_bytes += row_size
                is_truncated = True
                reason = "PAYLOAD_SIZE_LIMIT"
                break
            output.append(row)
            used_bytes += row_size

        return {
            "rows": output,
            "is_truncated": is_truncated,
            "truncation_reason": reason,
        }


__all__ = ["MAX_PAYLOAD_BYTES", "ResultFormatter"]
