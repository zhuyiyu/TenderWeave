"""Compatibility alias for the settings router and its module-level configuration."""

import sys

from interfaces.api.routers import settings

sys.modules[__name__] = settings
