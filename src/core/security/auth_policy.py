"""Authorization for confirmations made by a trusted human operator."""

from typing import Literal

from core.models import ActorContext, Scope
from core.security.access import AccessControl

ConfirmationAction = Literal["material.confirm", "ocr.confirm"]


def require_confirmation(
    actor: ActorContext, scope: Scope, action: ConfirmationAction, access: AccessControl | None,
) -> None:
    actor.approver_id()
    if access is not None:
        access.authorize(actor, scope, action)
