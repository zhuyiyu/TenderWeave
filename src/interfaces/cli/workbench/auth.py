"""Natural-person login and session commands for the workbench CLI."""
from __future__ import annotations

from typing import Any

import typer

from interfaces.cli import auth_store
from interfaces.cli.client import EXIT_INPUT, CliError

from .apps import auth_app
from .transport import _emit_payload, _rt

@auth_app.command("login-session")
def login_session(
    username: str | None = typer.Option(None, "--username", help="登录账号"),
    password_stdin: bool = typer.Option(False, "--password-stdin", help="从标准输入读取密码"),
) -> None:
    rt = _rt()
    if not rt.server:
        raise CliError("login-session 仅在 --server 模式可用", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    from rich.prompt import Prompt

    password = sys_stdin_line() if password_stdin else Prompt.ask("登录密码", password=True)
    if not password:
        raise CliError("密码不能为空", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    payload: dict[str, Any] = {"username": username or rt.operator, "password": password}
    response = rt.request("POST", "/api/v1/auth/cli-session", json_body=payload)
    origin = rt.server
    saved = auth_store.save_session(
        origin,
        token=str(response.get("token") or ""),
        subject=str(response.get("subject") or (username or rt.operator)),
        actor_type=str(response.get("actor_type") or "human"),
        expires_in=int(response.get("expires_in") or 0),
        session_file=rt.session_file,
    )
    _emit_payload({"ok": True, "origin": saved["origin"], "subject": saved["subject"],
                           "expires_at": saved["expires_at"]})


def sys_stdin_line() -> str:
    import sys

    return sys.stdin.readline(1026).removesuffix("\n").removesuffix("\r")


@auth_app.command("status")
def auth_status() -> None:
    rt = _rt()
    if rt.server:
        who = rt.request("GET", "/api/v1/auth/whoami")
        session = auth_store.get_session(rt.server, session_file=rt.session_file)
        _emit_payload({"ok": True, "mode": "server", "whoami": who,
                               "session_present": session is not None})
        return
    _emit_payload({"ok": True, "mode": "local", "actor": rt.actor().model_dump(mode="json"),
                           "sessions": auth_store.status(session_file=rt.session_file)})


@auth_app.command("logout")
def auth_logout(
    all_sessions: bool = typer.Option(False, "--all"),
) -> None:
    rt = _rt()
    removed: list[str] = []
    if rt.server and not all_sessions:
        try:
            rt.request("POST", "/api/v1/auth/logout", json_body={})
        except CliError:
            pass
    result = auth_store.delete_session(rt.server, all_sessions=all_sessions,
                                       session_file=rt.session_file)
    removed = list(result.get("removed") or [])
    _emit_payload({"ok": True, "removed": removed})
