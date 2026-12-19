"""Qwen3.5 单请求推理。所有可变状态只在 ModelAPI 的 LLM 锁内使用。"""

from __future__ import annotations

import copy
import logging
from typing import Any

logger = logging.getLogger(__name__)


class SystemPrefix:
    """仅保留一份系统指令快照。每次生成使用独立的 KV、卷积和递归状态。"""

    def __init__(self, minimum: int) -> None:
        self.minimum = minimum
        self.ids: list[int] = []
        self.cache: Any = None
        self.hits = 0
        self.builds = 0

    def select(
        self,
        prompt: str,
        system: str,
        ids: list[int],
        offsets: list[list[int]],
    ) -> list[int]:
        start = prompt.find(system) if system else -1
        if not self.minimum or start < 0:
            return []
        end = start + len(system)
        # 在最终模板的分词上取边界，跨界 token 和至少一个后续 token 留给本轮。
        length = next((i for i, (_, stop) in enumerate(offsets) if stop > end), len(ids) - 1)
        # 对齐当前 Transformers Gated DeltaNet 的 64 token 分块，避免拆开递归块。
        length -= length % 64
        return ids[:length] if length >= self.minimum else []

    def prepare(self, model: Any, input_ids: Any, prefix: list[int]) -> Any:
        if not prefix or not self.minimum:
            return None
        try:
            if prefix == self.ids:
                self.hits += 1
            else:
                self.cache = model(
                    input_ids=input_ids[:, : len(prefix)], use_cache=True, logits_to_keep=1
                ).past_key_values
                self.ids = prefix
                self.builds += 1
            return copy.deepcopy(self.cache)
        except Exception:
            logger.exception("禁用系统前缀缓存，恢复完整输入")
            self.minimum, self.ids, self.cache = 0, [], None
            return None
