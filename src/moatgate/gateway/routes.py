"""Mount both API families (plan section 5c).

| Path                                  | Family                                         |
|---------------------------------------|------------------------------------------------|
| ``/openai/v1/...``                    | always OpenAI                                   |
| ``/anthropic/v1/...``                 | always Anthropic                                |
| ``/v1/chat/completions``, audio, images | OpenAI                                         |
| ``/v1/messages``, ``/v1/messages/count_tokens`` | Anthropic                               |
| ``/v1/models``, ``/v1/models/{id}``   | by header: ``anthropic-version`` -> Anthropic   |
"""

from __future__ import annotations

from fastapi import Depends, FastAPI, Request

from ..auth import Principal, get_principal
from . import anthropic_api, openai_api
from .router import Gateway


def mount(app: FastAPI, core) -> None:
    core.gateway = Gateway(core)
    core.controller.on_instance_stopped = core.gateway.cleanup_instance
    for method, path, fn in openai_api.ROUTES + openai_api.MODEL_ROUTES:
        app.add_api_route("/openai" + path, fn, methods=[method], tags=["openai"])
    for method, path, fn in openai_api.ROUTES:
        app.add_api_route(path, fn, methods=[method], tags=["openai"])
    for method, path, fn in anthropic_api.ROUTES + anthropic_api.MODEL_ROUTES:
        app.add_api_route("/anthropic" + path, fn, methods=[method], tags=["anthropic"])
    for method, path, fn in anthropic_api.ROUTES:
        app.add_api_route(path, fn, methods=[method], tags=["anthropic"])

    @app.get("/v1/models", tags=["models"])
    async def models(request: Request, limit: int = 20, after_id: str | None = None, before_id: str | None = None,
                     p: Principal = Depends(get_principal)):
        if "anthropic-version" in request.headers:
            return await anthropic_api.anthropic_models(request, p, limit, after_id, before_id)
        return await openai_api.openai_models(request, p)

    @app.get("/v1/models/{model_id:path}", tags=["models"])
    async def model(model_id: str, request: Request, p: Principal = Depends(get_principal)):
        if "anthropic-version" in request.headers:
            return await anthropic_api.anthropic_model_get(model_id, request, p)
        return await openai_api.openai_model_get(model_id, request, p)

    app.add_api_route("/outputs/{kind}/{name}", openai_api.outputs, methods=["GET"], include_in_schema=False)
