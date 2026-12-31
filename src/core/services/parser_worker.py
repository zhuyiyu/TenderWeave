"""Isolated parser subprocess: bounded input, no DB/network credentials."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if os.name != "nt":
    import resource
else:  # Windows has no POSIX resource limits; the Job Object enforces limits.
    resource = None

from core.security.linux_seccomp import install_socket_filter
from core.security.windows_parser_sandbox import current_process_is_appcontainer
from core.services.parser import SourceParser


def _set_limits() -> None:
    if resource is None:
        return
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 121))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_FSIZE, (128 * 1024 * 1024, 128 * 1024 * 1024))


def _install_network_seccomp() -> bool:
    return install_socket_filter(allow_unix=False)


def _platform_is_windows() -> bool:
    return os.name == "nt"


def _isolation_ready() -> bool:
    if _platform_is_windows():
        return current_process_is_appcontainer()
    return _install_network_seccomp()


def _write_result(payload: dict) -> None:
    target = os.environ.get("GAW_PARSE_RESULT")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not target:
        sys.stdout.buffer.write(raw)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)


def main(argv: list[str]) -> int:
    if len(argv) not in {3, 4, 5, 6, 7}:
        return 2
    display_name, input_name = argv[1], argv[2]
    allow_hyperlinks = len(argv) >= 4 and argv[3] == "1"
    try:
        max_bytes = int(argv[4]) if len(argv) >= 5 else None
        max_expanded_bytes = int(argv[5]) if len(argv) >= 6 else None
    except ValueError:
        return 2
    mode = argv[6] if len(argv) == 7 else "units"
    if mode not in {"units", "blocks"}:
        return 2
    try:
        _set_limits()
        if not _isolation_ready():
            empty_key = "blocks" if mode == "blocks" else "units"
            _write_result({empty_key: [], "issues": [{
                "code": "PARSER_UNAVAILABLE", "detail": "文档解析隔离不可用", "blocking": True,
            }]})
            return 0
        data = Path(input_name).read_bytes()
        parser = SourceParser(max_bytes=max_bytes)
        if mode == "blocks":
            from core.services.parser_projection import block_to_dict, project_document_blocks

            blocks, issues = project_document_blocks(
                parser, display_name, data, isolate=False,
                allow_external_hyperlinks=allow_hyperlinks, max_bytes=max_bytes,
                max_expanded_bytes=max_expanded_bytes,
            )
            payload = {
                "blocks": [block_to_dict(block) for block in blocks[:10_000]],
                "issues": [issue.model_dump(mode="json") for issue in issues],
            }
        else:
            result = parser.parse(
                display_name, data, isolate=False,
                allow_external_hyperlinks=allow_hyperlinks, max_bytes=max_bytes,
                max_expanded_bytes=max_expanded_bytes,
            )
            payload = {
                "units": [unit.model_dump(mode="json") for unit in result.units[:10_000]],
                "issues": [issue.model_dump(mode="json") for issue in result.issues],
            }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > 128 * 1024 * 1024:
            empty_key = "blocks" if mode == "blocks" else "units"
            _write_result({empty_key: [], "issues": [{"code": "PARSE_LIMIT_EXCEEDED", "detail": "输出超过上限", "blocking": True}]})
            return 0
        _write_result(payload)
        return 0
    except Exception:
        empty_key = "blocks" if mode == "blocks" else "units"
        _write_result({empty_key: [], "issues": [{"code": "PARSER_FAILED", "detail": "解析失败", "blocking": True}]})
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
