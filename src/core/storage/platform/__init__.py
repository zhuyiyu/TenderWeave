"""Cross-platform filesystem/lock adapters (Phase 2a)."""

from core.storage.platform.factory import get_fs_adapter
from core.storage.platform.base import PlatformFsAdapter

__all__ = ["PlatformFsAdapter", "get_fs_adapter"]
