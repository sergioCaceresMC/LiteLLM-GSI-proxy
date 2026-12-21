"""Authenticate LiteLLM inference and the selected Ollama routes."""

import os
import re
from hmac import compare_digest
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path

import httpx
import yaml
from fastapi import Request
from litellm.proxy._types import ProxyException, UserAPIKeyAuth
from litellm.proxy.proxy_server import app as litellm_app
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from ollama_proxy import OLLAMA_ROUTES, OllamaProxy

INFERENCE_ROUTES = {
    ("GET", "/v1/models"),
    ("POST", "/v1/chat/completions"),
}


def has_inference_key(scope: Scope) -> bool:
    headers = [value for name, value in scope["headers"] if name == b"authorization"]
    if len(headers) != 1:
        return False

    parts = headers[0].split()
    if len(parts) != 2 or parts[0].lower() != b"bearer":
        return False

    expected = os.environ.get("GATEWAY_INFERENCE_KEY", "").encode()
    return bool(expected) and compare_digest(parts[1], expected)


async def authenticate(request: Request, api_key: str) -> UserAPIKeyAuth:
    if not has_inference_key(request.scope):
        raise ProxyException(
            message="Invalid or missing bearer token",
            type="authentication_error",
            param=None,
            code=401,
        )
    return UserAPIKeyAuth(
        api_key=os.environ["GATEWAY_INFERENCE_KEY"],
        user_id="gateway-inference",
        user_role="internal_user",
    )


def load_config() -> tuple[dict[str, httpx.URL], list[str]]:
    config_path = os.environ.get("CONFIG_FILE_PATH", "")
    if not config_path or not Path(config_path).is_file():
        raise ValueError("CONFIG_FILE_PATH must point to the deployed YAML")
    config = yaml.safe_load(Path(config_path).read_text())
    instances = config.get("ollama_instances") if isinstance(config, dict) else None
    if not isinstance(instances, dict) or "ollama1" not in instances:
        raise ValueError("Configure ollama_instances with ollama1 as the default")
    urls = {}
    for alias, address in instances.items():
        if not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", alias):
            raise ValueError("Use lowercase Ollama instance aliases")
        if not isinstance(address, str):
            raise ValueError(f"Ollama URL for {alias} must be a string")
        url = httpx.URL(address)
        if (
            url.scheme not in ("http", "https")
            or not url.host
            or url.userinfo
            or url.path != "/"
            or url.query
            or url.fragment
        ):
            raise ValueError(f"Ollama URL for {alias} must be an HTTP(S) origin")
        urls[alias] = url

    model_list = config["model_list"]
    wildcards = [entry for entry in model_list if entry["model_name"] == "ollama_chat/*"]
    if len(wildcards) != 1:
        raise ValueError("Configure exactly one ollama_chat/* route")
    params = wildcards[0]["litellm_params"]
    if params["model"] != "ollama_chat/*" or httpx.URL(params["api_base"]) != urls["ollama1"]:
        raise ValueError("The ollama_chat/* route must point to ollama1")
    aliases = list(dict.fromkeys(
        entry["model_name"] for entry in model_list if "*" not in entry["model_name"]
    ))
    if any(alias.startswith("ollama_chat/") for alias in aliases):
        raise ValueError("List Ollama models dynamically via ollama_instances")
    return urls, aliases


def validate_startup() -> None:
    inference_key = os.environ.get("GATEWAY_INFERENCE_KEY", "")
    master_key = os.environ.get("LITELLM_MASTER_KEY", "")
    if not inference_key or not master_key or inference_key == master_key:
        raise RuntimeError("Configure distinct inference and LiteLLM master keys")


class Gateway:
    ollama: OllamaProxy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            validate_startup()
            instances, aliases = load_config()
            cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))
            async with httpx.AsyncClient(trust_env=False, cookies=cookies) as client:
                self.ollama = OllamaProxy(client, instances, aliases)
                await litellm_app(scope, receive, send)
            return

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return

        path = scope["path"]
        raw_path = scope.get("raw_path")
        method = scope["method"]
        prefix = "/ollama/"
        instance, _, suffix = path.removeprefix(prefix).partition("/")
        ollama_path = "/" + suffix
        is_ollama = (
            path.startswith(prefix)
            and instance in self.ollama.instances
            and (method, ollama_path) in OLLAMA_ROUTES
        )
        if (raw_path is not None and raw_path != path.encode()) or (
            not is_ollama and (method, path) not in INFERENCE_ROUTES
        ):
            response = JSONResponse({"error": {"message": "Not found"}}, status_code=404)
            await response(scope, receive, send)
            return

        if not has_inference_key(scope):
            response = JSONResponse(
                {"error": {"message": "Invalid or missing bearer token", "type": "authentication_error"}},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        if is_ollama:
            await self.ollama.forward(instance, ollama_path, scope, receive, send)
        elif path == "/v1/models":
            response = await self.ollama.models()
            await response(scope, receive, send)
        else:
            await litellm_app(scope, receive, send)


app = Gateway()
