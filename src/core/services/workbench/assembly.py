"""Composed assembly and editor service."""

from core.services.workbench.assembly_core import AssemblyCore
from core.services.workbench.editor import EditorMixin
from core.services.workbench.rewrite import RewriteMixin


from core.services.workbench.slice3 import Slice3Mixin


class AssemblyService(Slice3Mixin, AssemblyCore, EditorMixin, RewriteMixin):
    pass
