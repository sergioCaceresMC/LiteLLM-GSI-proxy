"""Exercise the gateway with LiteLLM and isolated HTTP backends."""

import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import yaml


class Backend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, content_type="application/json", status=200):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def json_body(self):
        if self.headers.get("Transfer-Encoding") == "chunked":
            chunks = []
            while size := int(self.rfile.readline().strip(), 16):
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            self.rfile.readline()
            return json.loads(b"".join(chunks))
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_GET(self):
        if self.path == "/api/tags":
            self.reply({"models": [{"name": model} for model in self.server.models]})
        elif self.path == "/v1/models":
            self.reply({"object": "list", "data": [{"id": model} for model in self.server.models]})
        elif self.path == "/api/ps":
            self.reply({"models": []})
        else:
            self.reply({"error": "unknown"}, status=404)

    def do_POST(self):
        body = self.json_body()
        if self.path == "/api/pull":
            if self.headers.get("Authorization") is not None or self.headers.get("Cookie") is not None:
                self.reply({"error": "gateway credential leaked upstream"}, status=400)
                return
            self.server.models.add(body["model"])
            self.reply(b'{"status":"downloading"}\n{"status":"success"}\n', "application/x-ndjson")
        elif self.path == "/api/chat":
            self.reply({
                "model": body["model"],
                "created_at": "2026-01-01T00:00:00Z",
                "message": {"role": "assistant", "content": "ollama"},
                "done": True,
                "done_reason": "stop",
            })
        elif self.path == "/v1/chat/completions":
            if body.get("stream"):
                self.reply(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n',
                           "text/event-stream")
                return
            self.reply({
                "id": "test", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "openai"},
                             "finish_reason": "stop"}],
            })
        else:
            self.reply({"error": "unknown"}, status=404)

    def do_DELETE(self):
        if self.path != "/api/delete":
            self.reply({"error": "unknown"}, status=404)
            return
        model = self.json_body()["model"]
        if model not in self.server.models:
            self.reply({"error": "missing model"}, status=404)
            return
        self.server.models.remove(model)
        self.reply(b"", status=204)


class GatewayTest(unittest.TestCase):
    def start_backend(self, model):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        server.models = {model}
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.resources.callback(server.server_close)
        self.resources.callback(thread.join)
        self.resources.callback(server.shutdown)
        return server

    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.default_backend = self.start_backend("llama-test")
        default = f"http://127.0.0.1:{self.default_backend.server_port}"
        other = f"http://127.0.0.1:{self.start_backend('gemma-test').server_port}"
        vllm = f"http://127.0.0.1:{self.start_backend('vllm-test').server_port}"

        project = Path(__file__).resolve().parents[1]
        directory = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        shutil.copyfile(project / "gateway.py", directory / "gateway.py")
        config_file = directory / "config.yaml"
        config = yaml.safe_load((project / "config.yaml").read_text())
        config["ollama_instances"] = {"ollama1": default, "ollama2": other}
        config["model_list"] = [
            {"model_name": "vllm-test", "litellm_params": {
                "api_base": f"{vllm}/v1", "model": "hosted_vllm/vllm-test", "api_key": "test",
            }},
            {"model_name": "ollama_chat/*", "litellm_params": {
                "api_base": default, "model": "ollama_chat/*",
            }},
        ]
        config_file.write_text(yaml.safe_dump(config))
        self.resources.enter_context(patch.dict(os.environ, {
            "CONFIG_FILE_PATH": str(config_file),
            "LITELLM_OFFLINE_MODE": "true",
            "LITELLM_MASTER_KEY": "sk-test-master-separate-from-the-inference-key",
            "GATEWAY_INFERENCE_KEY": "gateway-test-client",
        }))
        from starlette.testclient import TestClient

        from gateway import app

        self.client = self.resources.enter_context(TestClient(app))
        self.auth = {"Authorization": "Bearer gateway-test-client"}

    def model_ids(self, path="/v1/models"):
        response = self.client.get(path, headers=self.auth)
        self.assertEqual(response.status_code, 200, response.text)
        return {model["id"] for model in response.json()["data"]}

    def test_authentication_and_path_allowlist(self):
        path = "/ollama/ollama1/api/delete"
        for headers in ({}, {"Authorization": f"Bearer {os.environ['LITELLM_MASTER_KEY']}"}):
            self.assertEqual(self.client.request("DELETE", path, headers=headers).status_code, 401)
        for path in ("/ollama/unknown/v1/models", "/ollama/ollama1/api/version", "/docs"):
            self.assertEqual(self.client.get(path, headers=self.auth).status_code, 404)

    def test_live_catalog_mutation_and_instance_routing(self):
        self.assertEqual(self.model_ids(), {"vllm-test", "ollama_chat/llama-test"})
        self.assertEqual(self.model_ids("/ollama/ollama2/v1/models"), {"gemma-test"})
        model = {"model": "download-test"}
        headers = {**self.auth, "Cookie": "client-cookie=private"}
        with self.client.stream("POST", "/ollama/ollama1/api/pull", headers=headers, json=model) as result:
            self.assertEqual(result.status_code, 200)
            self.assertEqual(list(result.iter_lines()), ['{"status":"downloading"}', '{"status":"success"}'])
        self.assertIn("ollama_chat/download-test", self.model_ids())
        self.assertEqual(self.model_ids("/ollama/ollama2/v1/models"), {"gemma-test"})
        deleted = self.client.request("DELETE", "/ollama/ollama1/api/delete", headers=self.auth, json=model)
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.assertNotIn("ollama_chat/download-test", self.model_ids())

    def test_inference_with_litellm_and_per_instance(self):
        messages = [{"role": "user", "content": "Respond briefly"}]
        for path, model, expected in (
            ("/v1/chat/completions", "ollama_chat/llama-test", "ollama"),
            ("/v1/chat/completions", "vllm-test", "openai"),
            ("/ollama/ollama2/v1/chat/completions", "gemma-test", "openai"),
        ):
            with self.subTest(path=path, model=model):
                result = self.client.post(path, headers=self.auth, json={
                    "model": model, "messages": messages, "stream": False,
                })
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["choices"][0]["message"]["content"], expected)

    def test_sse_and_unavailable_instance(self):
        body = {"model": "gemma-test", "messages": [{"role": "user", "content": "Hi"}], "stream": True}
        with self.client.stream(
            "POST", "/ollama/ollama2/v1/chat/completions", headers=self.auth, json=body,
        ) as result:
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["content-type"], "text/event-stream")
            self.assertIn("data: [DONE]", result.iter_lines())

        self.default_backend.shutdown()
        self.default_backend.server_close()
        self.assertEqual(self.model_ids(), {"vllm-test"})
        result = self.client.get("/ollama/ollama1/api/tags", headers=self.auth)
        self.assertEqual(result.status_code, 502)
        self.assertEqual(self.model_ids("/ollama/ollama2/v1/models"), {"gemma-test"})


if __name__ == "__main__":
    unittest.main()
