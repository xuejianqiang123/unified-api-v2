"""FakeTransport：按预设序列返回响应的假上游，对应 mock 上游 / fake httptest。

不发起任何网络请求；每次 ``send()`` 都记录一份请求快照到 ``calls``，
便于阶段 1 对拍时断言「调用次序」和「请求内容」。
"""
from __future__ import annotations

import copy
import json
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = ["FakeResponse", "FakeTransport"]


@dataclass(frozen=True)
class FakeResponse:
    status: int
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        return json.loads(self.body)


ResponseSpec = FakeResponse | Mapping[str, Any] | int | str


def _coerce_response(spec: ResponseSpec) -> FakeResponse:
    if isinstance(spec, FakeResponse):
        return spec
    if isinstance(spec, int):
        return FakeResponse(status=spec)
    if isinstance(spec, str):
        return FakeResponse(status=200, body=spec)
    if isinstance(spec, Mapping):
        return FakeResponse(
            status=int(spec.get("status", 200)),
            body=str(spec.get("body", "")),
            headers=dict(spec.get("headers", {})),
        )
    raise TypeError(f"不支持的响应描述: {type(spec)!r}")


class FakeTransport:
    def __init__(self, responses: Sequence[ResponseSpec] | None = None) -> None:
        self._initial: list[FakeResponse] = [
            _coerce_response(item) for item in (responses or [])
        ]
        self._queue: deque[FakeResponse] = deque(self._initial)
        self.calls: list[dict[str, Any]] = []

    @property
    def remaining(self) -> int:
        return len(self._queue)

    def send(
        self,
        request: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> FakeResponse:
        """返回下一个预设响应，并记录请求快照。

        请求可用 dict 或关键字传入，例如 ``send({"method": "GET", "url": "..."})``
        或 ``send(method="GET", url="...")``。响应耗尽时直接报错——
        让缺失的预设在测试中暴露，而不是静默返回假成功。
        """
        merged: dict[str, Any] = dict(request) if request else {}
        merged.update(kwargs)
        self.calls.append(copy.deepcopy(merged))
        if not self._queue:
            raise RuntimeError(
                f"FakeTransport 预设响应已耗尽（第 {len(self.calls)} 次调用）"
            )
        return self._queue.popleft()

    def set_responses(self, responses: Sequence[ResponseSpec]) -> None:
        self._initial = [_coerce_response(item) for item in responses]
        self.reset()

    def reset(self) -> None:
        self._queue = deque(self._initial)
        self.calls.clear()
