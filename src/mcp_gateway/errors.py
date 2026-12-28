"""Gateway error types. Each maps to a stable error code the agent can act on."""

from __future__ import annotations

from mcp_gateway.models import ErrorInfo


class GatewayError(Exception):
    code = "gateway_error"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None, retryable: bool | None = None):
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if retryable is not None:
            self.retryable = retryable

    def info(self) -> ErrorInfo:
        return ErrorInfo(code=self.code, message=self.message, retryable=self.retryable)


class AuthError(GatewayError):
    code = "unauthorized"


class ForbiddenError(GatewayError):
    code = "forbidden"


class NotFoundError(GatewayError):
    code = "not_found"


class InvalidArgumentsError(GatewayError):
    code = "invalid_arguments"


class RateLimitedError(GatewayError):
    code = "rate_limited"
    retryable = True


class UpstreamError(GatewayError):
    code = "upstream_error"
    retryable = True


class UpstreamTimeoutError(GatewayError):
    code = "timeout"
    retryable = True


class CircuitOpenError(GatewayError):
    code = "upstream_unavailable"
    retryable = True


class ConfirmationRequiredError(GatewayError):
    code = "confirmation_required"


class ConnectRequiredError(GatewayError):
    code = "connect_required"


class QuarantinedError(GatewayError):
    code = "tool_quarantined"


class ConflictError(GatewayError):
    code = "conflict"
