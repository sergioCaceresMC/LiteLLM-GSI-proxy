"""Route the gateway's explicitly supported Ollama operations."""

import logging

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.types import Receive, Scope, Send

OLLAMA_ROUTES = {
    ("GET", "/v1/models"),
    ("POST", "/v1/chat/completions"),
    ("GET", "/api/tags"),
    ("GET", "/api/ps"),
    ("POST", "/api/show"),
    ("POST", "/api/pull"),
    ("POST", "/api/generate"),
    ("POST", "/api/copy"),
    ("DELETE", "/api/delete"),
}
logger = logging.getLogger("uvicorn.error")


def upstream_error(status_code: int) -> JSONResponse:
    message = "Ollama response timed out" if status_code == 504 else "Ollama backend unavailable"
    return JSONResponse({"error": {"message": message}}, status_code=status_code)


class OllamaProxy:
    def __init__(
        self,
        client: httpx.AsyncClient,
        instances: dict[str, httpx.URL],
        model_aliases: list[str],
    ) -> None:
        self.client = client
        self.instances = instances
        self.model_aliases = model_aliases

    async def models(self) -> JSONResponse:
        entries = [
            {"id": alias, "object": "model", "created": 0, "owned_by": "gateway"}
            for alias in self.model_aliases
        ]
        try:
            response = await self.client.get(
                self.instances["ollama1"].copy_with(path="/api/tags"),
                timeout=httpx.Timeout(5),
            )
            response.raise_for_status()
            payload = response.json()
            models = payload.get("models") if isinstance(payload, dict) else None
            if not isinstance(models, list):
                raise ValueError("Invalid Ollama model list")
        except (httpx.HTTPError, ValueError):
            logger.warning("Ollama instance ollama1 could not provide its model list")
            return JSONResponse({"object": "list", "data": entries})

        seen = set(self.model_aliases)
        for model in models:
            name = model.get("name") if isinstance(model, dict) else None
            if not isinstance(name, str) or not name:
                continue
            alias = f"ollama_chat/{name}"
            if alias not in seen:
                entries.append({"id": alias, "object": "model", "created": 0, "owned_by": "ollama"})
                seen.add(alias)
        return JSONResponse({"object": "list", "data": entries})

    async def forward(
        self, instance: str, path: str, scope: Scope, receive: Receive, send: Send
    ) -> None:
        request = Request(scope, receive)
        url = self.instances[instance].copy_with(path=path, query=scope["query_string"] or None)
        headers = {
            key: request.headers[key]
            for key in ("accept", "content-type", "content-encoding")
            if key in request.headers
        }
        upstream_request = self.client.build_request(
            request.method,
            url,
            headers=headers,
            content=None if request.method == "GET" else request.stream(),
            timeout=httpx.Timeout(600 if path == "/api/pull" else 120, connect=5),
        )
        try:
            upstream = await self.client.send(upstream_request, stream=True)
        except httpx.TimeoutException:
            await upstream_error(504)(scope, receive, send)
            return
        except httpx.RequestError:
            await upstream_error(502)(scope, receive, send)
            return

        try:
            if upstream.has_redirect_location:
                await upstream_error(502)(scope, receive, send)
                return

            response_headers = {
                key: upstream.headers[key]
                for key in ("content-type", "content-encoding", "content-length")
                if key in upstream.headers
            }
            if upstream.status_code in (204, 304):
                response = Response(status_code=upstream.status_code, headers=response_headers)
            else:
                response = StreamingResponse(
                    upstream.aiter_raw(),
                    status_code=upstream.status_code,
                    headers=response_headers,
                )
            await response(scope, receive, send)
        finally:
            await upstream.aclose()
