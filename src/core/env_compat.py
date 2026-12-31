"""Bridge public ``TW_*`` environment variables to internal ``GAW_*`` keys.

The module is intentionally dependency-free so entry points can import it and
apply the bridge before reading configuration or evaluating environment-based
defaults. Values are only copied into ``os.environ`` and never logged.
"""

from __future__ import annotations

import os

_PUBLIC_PREFIX = "TW_"
_INTERNAL_PREFIX = "GAW_"


def apply_tw_env_bridge() -> None:
    """Mirror every ``TW_<KEY>`` onto ``GAW_<KEY>`` with ``TW_*`` taking precedence."""
    for key, value in list(os.environ.items()):
        if not key.startswith(_PUBLIC_PREFIX) or len(key) == len(_PUBLIC_PREFIX):
            continue
        os.environ[f"{_INTERNAL_PREFIX}{key[len(_PUBLIC_PREFIX) :]}"] = value
