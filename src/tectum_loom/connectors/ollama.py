"""Ollama connector — the local LLM runtime as tools.

Tools: `list_models`, `loaded_models`, `chat`, `generate`.

Options:
    url        e.g. http://192.0.2.10:11434
    timeout    per-call seconds (default 120 — generation is slow)
    default_model   used when a call omits `model`
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from .base import Connector, ConnectorError, Probe, ToolSpec

_GB = 1_000_000_000


class OllamaConnector(Connector):
    kind = "ollama"

    def __init__(self, name: str, options: dict[str, Any]):
        super().__init__(name, options)
        self.base = str(self.require("url")).rstrip("/")
        self.timeout = float(self.opt("timeout", 120))
        self.default_model = self.opt("default_model")
        self._client = httpx.AsyncClient(timeout=self.timeout, transport=options.get("_transport"))

    async def close(self) -> None:
        await self._client.aclose()

    async def tools(self) -> list[ToolSpec]:
        model = {"type": "string", "description": "Model tag, e.g. qwen2.5:7b"}
        if self.default_model:
            model = {**model, "default": self.default_model}
        temperature = {"type": "number", "default": 0.7}
        return [
            ToolSpec("list_models", "List models available (downloaded) in Ollama"),
            ToolSpec("loaded_models", "List models currently loaded in VRAM and their memory use"),
            ToolSpec("chat", "Single-turn chat completion on a local model", {
                "type": "object",
                "properties": {
                    "model": model,
                    "message": {"type": "string", "description": "User message"},
                    "system": {"type": "string", "description": "Optional system prompt"},
                    "temperature": temperature,
                },
                "required": ["message"] if self.default_model else ["model", "message"],
            }, read_only=False),
            ToolSpec("generate", "Raw completion on a local model", {
                "type": "object",
                "properties": {
                    "model": model,
                    "prompt": {"type": "string"},
                    "temperature": temperature,
                },
                "required": ["prompt"] if self.default_model else ["model", "prompt"],
            }, read_only=False),
        ]

    def _model(self, args: dict[str, Any]) -> str:
        m = args.get("model") or self.default_model
        if not m:
            raise ConnectorError("`model` is required (no default_model configured)")
        return str(m)

    async def invoke(self, tool: str, args: dict[str, Any]) -> Any:
        if tool == "list_models":
            r = await self._client.get(f"{self.base}/api/tags")
            r.raise_for_status()
            return [{"name": m["name"], "size_gb": round(m.get("size", 0) / _GB, 1),
                     "modified_at": m.get("modified_at")} for m in r.json().get("models", [])]

        if tool == "loaded_models":
            r = await self._client.get(f"{self.base}/api/ps")
            r.raise_for_status()
            return [{"name": m["name"], "vram_gb": round(m.get("size_vram", 0) / _GB, 1),
                     "expires_at": m.get("expires_at")} for m in r.json().get("models", [])]

        if tool == "chat":
            messages = []
            if args.get("system"):
                messages.append({"role": "system", "content": args["system"]})
            messages.append({"role": "user", "content": args["message"]})
            payload = {"model": self._model(args), "messages": messages, "stream": False,
                       "options": {"temperature": float(args.get("temperature", 0.7))}}
            r = await self._client.post(f"{self.base}/api/chat", json=payload)
            r.raise_for_status()
            return r.json().get("message", {}).get("content", "")

        if tool == "generate":
            payload = {"model": self._model(args), "prompt": args["prompt"], "stream": False,
                       "options": {"temperature": float(args.get("temperature", 0.7))}}
            r = await self._client.post(f"{self.base}/api/generate", json=payload)
            r.raise_for_status()
            return r.json().get("response", "")

        raise ConnectorError(f"unknown tool {tool!r}")

    async def probe(self) -> Probe:
        t0 = time.monotonic()
        try:
            r = await self._client.get(f"{self.base}/api/tags", timeout=5)
            n = len(r.json().get("models", [])) if r.status_code == 200 else 0
            return Probe(r.status_code == 200, (time.monotonic() - t0) * 1000, f"{n} models")
        except Exception as e:  # noqa: BLE001
            return Probe(False, -1, f"{type(e).__name__}: {e}")
