from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class ModelResponse:
    text: str
    usage: dict[str, Any]
    finish_reason: str | None
    request: dict[str, Any]
    latency_ms: int


class BackendError(RuntimeError):
    def __init__(self, message: str, *, retriable: bool = False):
        super().__init__(message)
        self.retriable = retriable


def _endpoint(base_url: str, suffix: str) -> str:
    base = base_url.rstrip("/")
    return base if base.endswith(suffix) else base + suffix


def _request(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:1000]
        retriable = error.code == 429 or 500 <= error.code < 600
        raise BackendError(f"HTTP {error.code}: {body}", retriable=retriable) from error
    except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
        raise BackendError(f"网络请求失败：{error}", retriable=True) from error
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise BackendError(f"接口没有返回有效 JSON：{error}") from error


def _call_once(provider: dict[str, Any], messages: list[dict[str, str]], response_format: bool) -> ModelResponse:
    backend = provider["backend"]
    timeout = float(provider.get("timeout_seconds", 180))
    if backend == "openai":
        key_env = provider.get("key_env")
        key = os.environ.get(key_env, "") if key_env else ""
        if not key:
            raise BackendError(f"环境变量 {key_env} 没设；API Key 只从环境变量读取")
        payload: dict[str, Any] = {
            "model": provider["model"],
            "messages": messages,
        }
        if provider.get("temperature") is not None:
            payload["temperature"] = provider["temperature"]
        if provider.get("max_completion_tokens") is not None:
            payload["max_completion_tokens"] = int(provider["max_completion_tokens"])
        elif provider.get("max_tokens") is not None:
            payload["max_tokens"] = int(provider["max_tokens"])
        if response_format:
            payload["response_format"] = {"type": "json_object"}
        payload.update(provider.get("extra_body") or {})
        started = time.perf_counter()
        data = _request(
            _endpoint(provider["base_url"], "/chat/completions"),
            payload,
            {"Authorization": f"Bearer {key}"},
            timeout,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"].strip()
        except (KeyError, IndexError, TypeError, AttributeError) as error:
            raise BackendError(f"OpenAI-compatible 响应结构不完整：{str(data)[:1000]}") from error
        return ModelResponse(text, data.get("usage") or {}, choice.get("finish_reason"), payload, latency_ms)

    if backend == "ollama":
        payload = {
            "model": provider["model"],
            "stream": False,
            "messages": messages,
            "options": {},
        }
        if provider.get("temperature") is not None:
            payload["options"]["temperature"] = provider["temperature"]
        if response_format:
            payload["format"] = "json"
        if provider.get("max_tokens") is not None:
            payload["options"]["num_predict"] = int(provider["max_tokens"])
        elif provider.get("max_completion_tokens") is not None:
            payload["options"]["num_predict"] = int(provider["max_completion_tokens"])
        payload.update(provider.get("extra_body") or {})
        started = time.perf_counter()
        data = _request(_endpoint(provider["base_url"], "/api/chat"), payload, {}, timeout)
        latency_ms = int((time.perf_counter() - started) * 1000)
        try:
            text = data["message"]["content"].strip()
        except (KeyError, TypeError, AttributeError) as error:
            raise BackendError(f"Ollama 响应结构不完整：{str(data)[:1000]}") from error
        usage = {
            "prompt_tokens": data.get("prompt_eval_count"),
            "completion_tokens": data.get("eval_count"),
        }
        return ModelResponse(text, usage, data.get("done_reason"), payload, latency_ms)

    raise BackendError(f"不支持的后端：{backend}")


def call_model(provider: dict[str, Any], messages: list[dict[str, str]], *, response_format: bool = False) -> ModelResponse:
    retries = int(provider.get("retries", 3))
    backoff = float(provider.get("retry_backoff_seconds", 1.0))
    last_error: BackendError | None = None
    for attempt in range(retries + 1):
        try:
            return _call_once(provider, messages, response_format)
        except BackendError as error:
            last_error = error
            if not error.retriable or attempt >= retries:
                raise
            time.sleep(min(backoff * (2**attempt), 30.0))
    raise last_error or BackendError("未知模型调用错误")
