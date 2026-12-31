"""Shared Typer command groups for the workbench CLI."""
from __future__ import annotations

import typer

auth_app = typer.Typer(help="自然人登录与会话运维")
tender_app = typer.Typer(help="招标文件拆标、告警、断点续拆")
vendors_app = typer.Typer(help="原厂资料与核验")
deviation_app = typer.Typer(help="偏离表框定、草拟与导出")
outline_app = typer.Typer(help="技术标大纲")
draft_app = typer.Typer(help="章节起草与改写")
assembly_app = typer.Typer(help="合稿与成品导出")
review_app = typer.Typer(help="标书体检")
gaps_app = typer.Typer(help="待确认问题单与人机决策注入")
assets_app = typer.Typer(help="公共资产池与原厂材料复用审计")
