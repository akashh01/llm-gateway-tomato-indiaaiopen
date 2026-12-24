from enum import StrEnum


class ErrorKind(StrEnum):
    """Why a provider call failed. The router will use this to decide what to retry."""

    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    SERVER_ERROR = "server_error"
    AUTH = "auth"  # our provider key is missing or rejected, not the caller's
    BAD_REQUEST = "bad_request"  # the caller's request is at fault


CLIENT_STATUS = {
    ErrorKind.RATE_LIMITED: 429,
    ErrorKind.TIMEOUT: 504,
    ErrorKind.SERVER_ERROR: 502,
    ErrorKind.AUTH: 502,
    ErrorKind.BAD_REQUEST: 400,
}


class ProviderError(Exception):
    def __init__(self, kind: ErrorKind, provider: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.provider = provider
        self.message = message

    @property
    def client_status(self) -> int:
        return CLIENT_STATUS[self.kind]

    def body(self) -> dict:
        return error_body(self.message, self.kind)


def error_body(message: str, code: str) -> dict:
    """The error shape OpenAI clients expect."""
    kind = "invalid_request_error" if code == ErrorKind.BAD_REQUEST else "api_error"
    return {"error": {"message": message, "type": kind, "param": None, "code": str(code)}}
