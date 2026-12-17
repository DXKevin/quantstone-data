from __future__ import annotations

import json
import threading
import time
from contextlib import nullcontext
from typing import Any
from urllib.request import Request, urlopen

from .logging_config import log_event

_provider_gates: dict[str, threading.BoundedSemaphore] = {}
_tushare_api_gates: dict[str, threading.BoundedSemaphore] = {}
_provider_gates_lock = threading.Lock()


def _gate_for(provider: str) -> threading.BoundedSemaphore:
    with _provider_gates_lock:
        gate = _provider_gates.get(provider)
        if gate is None:
            gate = threading.BoundedSemaphore(value=2 if provider == "tushare" else 1)
            _provider_gates[provider] = gate
        return gate


def _api_gate_for(provider: str, payload: dict[str, Any]):
    if provider != "tushare":
        return nullcontext()
    api_name = payload.get("api_name")
    if not isinstance(api_name, str) or not api_name.strip():
        raise ValueError("TuShare 请求必须提供 api_name")
    with _provider_gates_lock:
        return _tushare_api_gates.setdefault(api_name, threading.BoundedSemaphore(1))


def post_json(
    provider: str,
    url: str,
    payload: dict[str, Any],
    *,
    timeout: float = 60,
    headers: dict[str, str] | None = None,
) -> dict:
    """TuShare 总并发 2、每接口 1；其他供应商保持总并发 1。"""
    request = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    gate = _gate_for(provider)
    api_gate = _api_gate_for(provider, payload)
    started = time.monotonic()
    # 先等待接口槽，避免同接口的排队请求占满供应商槽、阻塞其他接口。
    with api_gate, gate:
        waited = time.monotonic() - started
        if waited >= 0.01:
            log_event(
                "provider_api_concurrency_wait",
                provider=provider,
                api_name=payload.get("api_name") if provider == "tushare" else None,
                waited_seconds=round(waited, 3),
            )
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            body = json.load(response)
    if not isinstance(body, dict):
        raise ValueError(f"{provider} API 返回的 JSON 不是对象")
    return body
