"""V1.4 style distillation package (REQ-05).

The public classes live in :mod:`core.style.extractor`; this package re-exports
them lazily so the four-stage pipeline can be swapped without import churn.
"""

from __future__ import annotations

from typing import Any

def __getattr__(name: str) -> Any:
    from core.style import extractor

    try:
        return getattr(extractor, name)
    except AttributeError:
        raise AttributeError(f"module 'core.style' has no attribute {name!r}") from None
