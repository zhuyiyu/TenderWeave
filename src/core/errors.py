"""Domain errors with stable codes and adapter-neutral exit semantics.

`core/` must not import interaction frameworks.  The CLI/MCP/HTTP adapters map
the attributes below to their own error envelopes.
"""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """Base class for all business-level failures."""

    code: str = "INTERNAL_ERROR"
    http_status: int = 500
    cli_exit: int = 1
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        field: str | None = None,
        request_id: str = "local",
        retryable: bool | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.code
        self.field = field
        self.request_id = request_id
        if retryable is not None:
            self.retryable = retryable
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "code": self.code,
            "message": self.message,
            "request_id": self.request_id,
            "retryable": self.retryable,
        }
        if self.field:
            payload["field"] = self.field
        if self.details:
            payload["details"] = self.details
        return payload

    def __str__(self) -> str:  # pragma: no cover - convenience only
        return f"{self.code}: {self.message}"


class InvalidInputError(DomainError):
    code = "INVALID_INPUT"
    http_status = 422
    cli_exit = 2


class NotAcceptableError(DomainError):
    code = "NOT_ACCEPTABLE"
    http_status = 406


class UnauthenticatedError(DomainError):
    code = "UNAUTHENTICATED"
    http_status = 401
    cli_exit = 3


class ScopeDeniedError(DomainError):
    code = "SCOPE_DENIED"
    http_status = 403
    cli_exit = 3


class CrossProjectIsolationError(ScopeDeniedError):
    """A path or identifier attempted to escape the trusted project scope."""


class CrossLotReferenceError(ScopeDeniedError):
    """A reference pointed at another lot inside the same project."""


class OriginalsReadOnlyError(DomainError):
    code = "ORIGINALS_READ_ONLY"
    http_status = 403
    cli_exit = 3


class OriginalsHashMismatchError(DomainError):
    code = "ORIGINALS_HASH_MISMATCH"
    http_status = 409
    cli_exit = 5


class ReadOnlyOriginalsViolationError(OriginalsReadOnlyError):
    """Explicit read-only violation alias used by storage adapters/tests."""


class WritingPromptBlockedError(DomainError):
    code = "WRITING_PROMPT_BLOCKED"
    http_status = 422


class PromptContextLimitError(DomainError):
    code = "PROMPT_CONTEXT_LIMIT"
    http_status = 422


class NotFoundError(DomainError):
    code = "NOT_FOUND"
    http_status = 404
    cli_exit = 4


class InvalidStateError(DomainError):
    code = "INVALID_STATE"
    http_status = 409
    cli_exit = 5


class FormalContentUnverifiedError(DomainError):
    code = "FORMAL_CONTENT_UNVERIFIED"
    http_status = 409
    cli_exit = 5


class WorkspaceUpgradedError(DomainError):
    code = "WORKSPACE_UPGRADED"
    http_status = 409
    cli_exit = 5


class ZoneLockedError(DomainError):
    code = "ZONE_LOCKED"
    http_status = 409
    cli_exit = 5


class QuickWorkspaceExpiredError(DomainError):
    code = "QUICK_WORKSPACE_EXPIRED"
    http_status = 410
    cli_exit = 4


class StaleApprovalError(DomainError):
    code = "STALE_APPROVAL"
    http_status = 409
    cli_exit = 5


class SourceChangedError(DomainError):
    code = "SOURCE_CHANGED"
    http_status = 409
    cli_exit = 5


class IdempotencyConflictError(DomainError):
    code = "IDEMPOTENCY_CONFLICT"
    http_status = 409
    cli_exit = 5


class ChecksBlockedError(DomainError):
    code = "CHECKS_BLOCKED"
    http_status = 409
    cli_exit = 6


class RateLimitError(DomainError):
    code = "RATE_LIMITED"
    http_status = 429
    cli_exit = 7
    retryable = True


class CopilotBusyError(DomainError):
    code = "COPILOT_BUSY"
    http_status = 409
    retryable = True


class StaleContextError(DomainError):
    code = "STALE_CONTEXT"
    http_status = 409


class BusyError(DomainError):
    code = "BUSY"
    http_status = 503
    cli_exit = 7
    retryable = True


class UploadStorageQuotaExceededError(DomainError):
    code = "UPLOAD_STORAGE_QUOTA_EXCEEDED"
    http_status = 507
    cli_exit = 7
    retryable = True


class UpstreamUnavailableError(DomainError):
    code = "UPSTREAM_UNAVAILABLE"
    http_status = 503
    cli_exit = 7
    retryable = True


class InternalError(DomainError):
    code = "INTERNAL_ERROR"


class InvalidModelConfigError(DomainError):
    code = "INVALID_MODEL_CONFIG"
    http_status = 422
    cli_exit = 2


class PackLoadError(DomainError):
    code = "PACK_LOAD_ERROR"
    http_status = 500
    cli_exit = 1


class SkillSecurityViolationError(DomainError):
    code = "SKILL_SECURITY_VIOLATION"
    http_status = 403
    cli_exit = 3


class AnchorVerificationError(DomainError):
    code = "ANCHOR_VERIFY_FAILED"
    http_status = 409
    cli_exit = 5


def map_os_error(exc: BaseException, *, operation: str = "文件操作", field: str | None = None) -> DomainError:
    """Translate filesystem failures into stable, user-readable domain errors."""
    import errno

    err_no = getattr(exc, "errno", None)
    if isinstance(exc, PermissionError) or err_no in {
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
    }:
        return ScopeDeniedError(f"{operation}被文件系统权限拒绝", field=field)
    if err_no == errno.ENAMETOOLONG:
        return InvalidInputError(f"{operation}路径或文件名过长", field=field)
    if err_no == errno.ENOSPC:
        return BusyError(f"{operation}失败：磁盘空间不足", field=field)
    return InvalidInputError(f"{operation}失败：{getattr(exc, 'strerror', None) or type(exc).__name__}", field=field)


class StaleOutlineRevisionError(InvalidStateError):
    code = "STALE_OUTLINE_REVISION"


class StaleRevisionError(InvalidStateError):
    code = "STALE_REVISION"


class StaleSourceVersionError(InvalidStateError):
    code = "SOURCE_VERSION_STALE"


class AnnotationWindowClosedError(InvalidStateError):
    code = "ANNOTATION_WINDOW_CLOSED"


class CrossReferenceBrokenError(InvalidStateError):
    code = "CROSS_REF_BROKEN"


class OperationKeyConflictError(InvalidStateError):
    code = "OPERATION_KEY_CONFLICT"


class AddendumTargetAmbiguousError(InvalidStateError):
    code = "ADDENDUM_TARGET_AMBIGUOUS"


class ActiveContentBlockedError(InvalidInputError):
    code = "ACTIVE_CONTENT_BLOCKED"


class TenderDeadlineExceededError(DomainError):
    code = "TENDER_DEADLINE_EXCEEDED"
    http_status = 504
    cli_exit = 7
    retryable = False
