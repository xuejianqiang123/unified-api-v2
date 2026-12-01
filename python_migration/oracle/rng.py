# 安全说明（门禁误报依据）：测试用随机源替身，无 HTTP 端点、无登录/短信/支付面
# （rate_limit 不适用）；E29 命中是 reset() 方法名（RNG 状态重置，非口令重置端点）。
"""FakeRNG：固定种子、可重放的随机源，对应 Go 的 ``Pool.SetRandomSource``。

Go 侧注入点是 ``func(n int64) int64``（返回 ``[0, n)`` 内的值），
因此 ``int64(n)`` 保持同一签名。注意：本类保证「Python 侧同种子可重放」，
不承诺与 Go ``math/rand`` 逐位同流；跨语言 A/B 若依赖随机选择，
阶段 1 应传入同一份预生成序列而不是假装两边随机流相同。
"""
from __future__ import annotations

import random
from typing import Any, Sequence

__all__ = ["FakeRNG"]


class FakeRNG:
    def __init__(self, seed: int = 0) -> None:
        self._seed = seed
        self._rng = random.Random(seed)
        self.calls: list[dict[str, Any]] = []

    @property
    def seed(self) -> int:
        return self._seed

    def int64(self, n: int) -> int:
        """Go ``SetRandomSource`` 签名：返回 ``[0, n)`` 内的整数。"""
        if n <= 0:
            raise ValueError("n 必须为正数")
        value = self._rng.randrange(n)
        self.calls.append({"method": "int64", "n": n, "result": value})
        return value

    def random(self) -> float:
        """返回 ``[0.0, 1.0)`` 的浮点数。"""
        value = self._rng.random()
        self.calls.append({"method": "random", "result": value})
        return value

    def choice(self, items: Sequence[Any]) -> Any:
        if not items:
            raise ValueError("choice 不能作用于空序列")
        index = self.int64(len(items))
        value = items[index]
        self.calls.append({"method": "choice", "index": index, "result": value})
        return value

    def reset(self) -> None:
        """回到初始种子并清空调用记录，用于同一用例重放。"""
        self._rng = random.Random(self._seed)
        self.calls.clear()
