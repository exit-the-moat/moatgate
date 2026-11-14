"""One error type, rendered in the shape of the API family the request belongs to (plan sections 5b and 5c).

- OpenAI: ``{"error": {"message", "type", "param", "code"}}``
- Anthropic: ``{"type": "error", "error": {"type", "message"}}``
- management API (``/api/*``): ``{"detail": ..., "type": ...}``
"""

from __future__ import annotations

import uuid

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

# Anthropic error types -> the closest OpenAI type string
_OPENAI_TYPE = {
    "invalid_request_error": "invalid_request_error",
    "authentication_error": "authentication_error",
    "permission_error": "permission_error",
    "not_found_error": "invalid_request_error",
    "request_too_large": "invalid_request_error",
    "rate_limit_error": "rate_limit_error",
    "overloaded_error": "server_error",
    "api_error": "server_error",
}


class APIError(Exception):
    def __init__(self, status: int, type: str, message: str, *, param: str | None = None, code: str | None = None,
                 retry_after: int | None = None, anthropic_status: int | None = None, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.type = type
        self.message = message
        self.param = param
        self.code = code
        self.retry_after = retry_after
        self.anthropic_status = anthropic_status
        self.extra = extra or {}


def overloaded(message: str, retry_after: int | None, *, queue_full: bool) -> APIError:
    """Queue full -> OpenAI 429; switching/draining -> OpenAI 503. Anthropic: 529 overloaded_error for both."""
    return APIError(429 if queue_full else 503, "overloaded_error", message, retry_after=retry_after,
                    anthropic_status=529, code="queue_full" if queue_full else "model_unavailable")


def family_for(request: Request) -> str:
    path = request.url.path
    if path.startswith("/anthropic/") or path.startswith("/v1/messages"):
        return "anthropic"
    if path.startswith("/v1/models") and "anthropic-version" in request.headers:
        return "anthropic"
    if path.startswith("/openai/") or path.startswith("/v1/"):
        return "openai"
    return "api"


def request_id() -> str:
    return "req_" + uuid.uuid4().hex[:24]


def render_error(request: Request, e: APIError) -> JSONResponse:
    fam = getattr(request.state, "api_family", None) or family_for(request)
    headers = {"request-id": getattr(request.state, "request_id", None) or request_id()}
    if e.retry_after is not None:
        headers["retry-after"] = str(max(1, int(e.retry_after)))
    if fam == "anthropic":
        status = e.anthropic_status or e.status
        body = {"type": "error", "error": {"type": e.type, "message": e.message}}
    elif fam == "openai":
        status = e.status
        body = {"error": {"message": e.message, "type": _OPENAI_TYPE.get(e.type, e.type), "param": e.param,
                          "code": e.code}}
    else:
        status = e.status
        body = {"detail": e.message, "type": e.type, **e.extra}
    return JSONResponse(body, status_code=status, headers=headers)


def install_handlers(app) -> None:
    @app.exception_handler(APIError)
    async def _api_error(request: Request, e: APIError):
        return render_error(request, e)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, e: RequestValidationError):
        errs = e.errors()
        first = errs[0] if errs else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body")
        msg = f"{loc}: {first.get('msg', 'invalid request')}" if loc else first.get("msg", "invalid request")
        return render_error(request, APIError(400 if family_for(request) != "api" else 422, "invalid_request_error",
                                              msg, param=loc or None, extra={"errors": [
                                                  {k: v for k, v in x.items() if k in ("loc", "msg", "type")}
                                                  for x in errs]}))
