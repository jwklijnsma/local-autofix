"""backend "openai": an OpenAI-compatible gateway (LiteLLM) with an API key."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ollama_client import OllamaClient, OllamaClientConfig, OllamaEndpoint
from orchestrator import build_client


class _Gateway(BaseHTTPRequestHandler):
    calls: list = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Gateway.calls.append((self.path, self.headers.get("Authorization"), body))
        data = json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_openai_backend_sends_key_and_num_ctx():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = OllamaClientConfig(endpoints=[OllamaEndpoint(f"http://127.0.0.1:{srv.server_port}", "gw")],
                                 model="qwen3-coder:30b", backend="openai", api_key="sk-test",
                                 heartbeat_interval_seconds=0)
        out = OllamaClient(cfg).chat([{"role": "user", "content": "hi"}])
        assert '"ok": true' in out
        path, auth, body = _Gateway.calls[-1]
        assert path == "/v1/chat/completions" and auth == "Bearer sk-test"
        assert body["model"] == "qwen3-coder:30b" and body["num_ctx"] > 0
    finally:
        srv.shutdown()


def test_build_client_accepts_openai_and_env_key(monkeypatch):
    monkeypatch.setenv("AUTOFIX_API_KEY", "sk-env")
    client = build_client({"ollama": {"backend": "openai", "model": "m",
                                      "endpoints": [{"host": "http://gw:4000"}]}})
    assert client.cfg.backend == "openai" and client.cfg.api_key == "sk-env"
