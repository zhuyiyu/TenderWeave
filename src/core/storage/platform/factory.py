"""Select the native filesystem adapter."""

from __future__ import annotations

from typing import Any


def get_fs_adapter() -> Any:
    """Import only the native adapter; Windows must never import fcntl."""
    from core.storage.platform import windows_sqlite

    if windows_sqlite.is_windows():
        from core.storage.platform.windows import WindowsFsAdapter

        return WindowsFsAdapter()
    from core.storage.platform.linux import LinuxFsAdapter

    return LinuxFsAdapter()
