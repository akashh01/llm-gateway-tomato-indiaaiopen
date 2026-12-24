from enum import StrEnum


class ErrorKind(StrEnum):
    """Why a provider call failed. Decides whether we retry, fall back or give up."""

    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    AUTH = "auth"  # our provider key is missing or rejected, not the caller's
    BAD_REQUEST = "bad_request"  # the caller's request is at fault


class GatewayError(Exception):
    """Any error a caller sees, in the shape OpenAI clients expect."""

    status = 500
    code = "internal_error"
    type = "api_error"

    def __init__(self, message: str, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.message = message
        self.headers = headers or {}

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "param": None,
                          "code": self.code}}


class InvalidRequest(GatewayError):
    status, code, type = 400, "bad_request", "invalid_request_error"


class InvalidApiKey(GatewayError):
    status, code, type = 401, "invalid_api_key", "authentication_error"


class ServiceUnavailable(GatewayError):
    status, code = 503, "service_unavailable"


class AllModelsFailed(GatewayError):
    status, code = 503, "all_models_failed"


class RateLimitExceeded(GatewayError):
    status, code, type = 429, "rate_limit_exceeded", "rate_limit_error"


class BudgetExceeded(GatewayError):
    status, code, type = 429, "budget_exceeded", "insufficient_quota"


class ProviderError(GatewayError):
    status = 502

    def __init__(
        self, kind: ErrorKind, provider: str, message: str, retry_after_s: float | None = None
    ):
        super().__init__(message)
        self.kind = kind
        self.provider = provider
        self.retry_after_s = retry_after_s
        self.code = str(kind)
        if kind is ErrorKind.BAD_REQUEST:
            self.status, self.type = 400, "invalid_request_error"
