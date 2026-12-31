"""Stable cursor pagination for V1.1 list projections."""

from __future__ import annotations

from typing import Any
from collections.abc import Callable, Iterable


def paginate(items: Iterable[Any], cursor: str | None, limit: int,
             key: Callable[[Any], str]) -> tuple[list[Any], str | None]:
    ordered = list(items)
    if cursor:
        position = next((index for index, item in enumerate(ordered) if key(item) == cursor), None)
        if position is not None:
            ordered = ordered[position + 1:]
        else:
            ordered = []
    page = ordered[:limit]
    next_cursor = key(page[-1]) if len(ordered) > limit and page else None
    return page, next_cursor
