"""Qwen3.5 单请求推理。所有可变状态只在 ModelAPI 的 LLM 锁内使用。"""

from __future__ import annotations

import copy
import inspect
import logging
import math
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

logger = logging.getLogger(__name__)


def _adapt_delta(kernel: Callable[..., Any]) -> Callable[..., Any]:
    # Transformers 同时传入注意力层的其他参数。只转交当前 FLA 版本支持的参数。
    names = inspect.signature(kernel).parameters

    def forward(q: Any, k: Any, v: Any, **kwargs: Any) -> Any:
        return kernel(q, k, v, **{name: val for name, val in kwargs.items() if name in names})

    return forward


def enable_fla(models: Any, config: dict[str, Any]) -> bool:
    """只在单模型 GPU 进程启动期绑定 Qwen3.5 的两个函数，失败时同时恢复。"""
    if not config.get("service_llm_fla") or models.llm.config.model_type != "qwen3_5_text":
        return False
    try:
        from fla.ops.gated_delta_rule import (
            chunk_gated_delta_rule,
            fused_recurrent_gated_delta_rule,
        )
        from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen

        original_chunk = qwen.torch_chunk_gated_delta_rule
        original_step = qwen.torch_recurrent_gated_delta_rule
        try:
            # 5.15.1 的自动发现不识别 FLA 的 fused_recurrent 前缀。
            qwen.torch_chunk_gated_delta_rule = _adapt_delta(chunk_gated_delta_rule)
            qwen.torch_recurrent_gated_delta_rule = _adapt_delta(fused_recurrent_gated_delta_rule)
            ids, expected = models.llm_warmup
            with models.torch.inference_mode():
                # 同时触发完整预填充、带历史的续算和单步解码的 Triton 编译。
                split = ids.shape[1] // 2
                past = models.llm(
                    input_ids=ids[:, :split], use_cache=True, logits_to_keep=1
                ).past_key_values
                reference = expected[:, :3]
                result = models.llm.generate(
                    input_ids=ids,
                    attention_mask=models.torch.ones_like(ids),
                    past_key_values=past,
                    do_sample=False,
                    max_new_tokens=reference.shape[1],
                )
                if not models.torch.equal(result[:, ids.shape[1] :], reference):
                    raise ValueError("fla_warmup_mismatch")
        except Exception:
            qwen.torch_chunk_gated_delta_rule = original_chunk
            qwen.torch_recurrent_gated_delta_rule = original_step
            raise
    except Exception:
        logger.exception("FLA 不可用，保留原始线性注意力")
        return False
    return True


def grouped_decode(
    module: Any,
    query: Any,
    key: Any,
    value: Any,
    attention_mask: Any,
    *,
    scaling: float,
    matmul: bool = False,
    **kwargs: Any,
) -> tuple[Any, None]:
    """单 token 共享同一个可见区间，将同组查询头合并到序列维，避免复制整段 KV。"""
    from torch.nn.functional import scaled_dot_product_attention

    batch, heads, length, width = query.shape
    if length != 1 or module.training or attention_mask is None:
        raise ValueError("expected_masked_single_token_inference")
    grouped = query.reshape(batch, key.shape[1], module.num_key_value_groups, width)
    if matmul:
        # 极短查询、长 KV 的场景中，分开执行矩阵乘法有时能用上更多计算单元。
        scores = (grouped @ key.transpose(-2, -1)).float().mul_(scaling)
        scores.masked_fill_(~attention_mask, -math.inf)
        result = scores.softmax(dim=-1).to(value.dtype) @ value
    else:
        result = scaled_dot_product_attention(grouped, key, value, attention_mask, scale=scaling)
    return result.reshape(batch, 1, heads, width), None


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

    def prepare(self, model: Any, input_ids: Any, prefix: list[int], *, warm: bool = False) -> Any:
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
            return None if warm else copy.deepcopy(self.cache)
        except Exception:
            logger.exception("禁用系统前缀缓存，恢复完整输入")
            self.minimum, self.ids, self.cache = 0, [], None
            return None


class GreedyGraph:
    """动态预填充后，单 token 解码复用一张 CUDA Graph。仅用于无填充的单条请求。"""

    def __init__(self, model: Any, capacity: int) -> None:
        import torch
        from transformers import StaticCache

        self.model = model
        self.cache = StaticCache(config=model.config, max_cache_len=capacity)
        self.token = torch.zeros((1, 1), dtype=torch.long, device=model.device)
        self.position = torch.zeros_like(self.token)
        self.slots = torch.arange(capacity, device=model.device).view(1, 1, 1, -1)
        eos = model.generation_config.eos_token_id
        self.eos = set(eos if isinstance(eos, list) else [eos])
        self.graph: Any = None
        self.grouped = False
        self.mode = "sdpa"
        self.step_ms: dict[str, float] = {}

    def prefill(self, ids: Any, past: Any) -> None:
        length = past.get_seq_length() if past is not None else 0
        output = self.model(
            input_ids=ids[:, length:], past_key_values=past, use_cache=True, logits_to_keep=1
        )
        # 图内引用的缓冲区地址必须固定，每轮先清空，再写入该请求的三类状态。
        self.cache.reset()
        for index, layer in enumerate(output.past_key_values.layers):
            if self.model.config.layer_types[index] == "linear_attention":
                self.cache.update_conv_state(layer.conv_states[0], index)
                self.cache.update_recurrent_state(layer.recurrent_states[0], index)
            else:
                self.cache.update(layer.keys, layer.values, index)
        self.position.fill_(ids.shape[1])
        self.token.copy_(output.logits[:, -1].argmax(-1, keepdim=True))

    def step(self) -> None:
        # 无填充单流。显式掩码避免读取预留槽或在捕获期间向 CPU 查询长度。
        mask = {"full_attention": self.slots <= self.position, "linear_attention": None}
        output = self.model(
            input_ids=self.token,
            position_ids=self.position,
            past_key_values=self.cache,
            attention_mask=mask,
            use_cache=True,
            logits_to_keep=1,
        )
        self.token.copy_(output.logits[:, -1].argmax(-1, keepdim=True))
        self.position.add_(1)

    def capture(self, ids: Any, expected: Any, mode: str = "sdpa") -> None:
        import torch
        from transformers import AttentionInterface

        # 只在录制解码步骤时改变注意力实现。变长预填充仍由原生 SDPA 负责。
        self.prefill(ids, None)
        previous = self.model.config._attn_implementation
        try:
            if mode != "sdpa":
                key = "qwen_" + mode
                AttentionInterface.register(key, partial(grouped_decode, matmul=mode == "matmul"))
                self.model.set_attn_implementation(key)
                if self.model.config._attn_implementation != key:
                    raise RuntimeError("grouped_attention_unavailable")
            self._record(torch)
        finally:
            if self.model.config._attn_implementation != previous:
                self.model.set_attn_implementation(previous)
        # 复用服务已有的预热结果校验重放，输出不一致时保留原始 generate。
        reference = expected[0, :3].tolist()
        generated = [item.item() for item in self.tokens(ids, None, len(reference), lambda: False)]
        if len(reference) < 2 or generated != reference:
            raise ValueError("graph_warmup_mismatch")

    def select(self, ids: Any, expected: Any, steps: int) -> None:
        import torch

        # 在同一卡、同一缓存容量下只比较通过预热校验的实现。只保留较快的图。
        graphs = {}
        for mode in ("grouped_sdpa", "matmul"):
            try:
                self.capture(ids, expected, mode)
                start = torch.cuda.Event(enable_timing=True)
                end = torch.cuda.Event(enable_timing=True)
                start.record()
                for _ in range(steps):
                    self.graph.replay()
                end.record()
                end.synchronize()
                self.step_ms[mode] = round(start.elapsed_time(end) / steps, 3)
                graphs[mode] = self.graph
            except Exception:
                logger.exception("跳过不可用的分组解码实现 %s", mode)
        if not graphs:
            self.capture(ids, expected)
            return
        self.mode = min(graphs, key=self.step_ms.__getitem__)
        self.grouped = True
        self.graph = graphs[self.mode]

    def _record(self, torch: Any) -> None:
        stream = torch.cuda.Stream()
        stream.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(stream):
            for _ in range(3):
                self.step()
        torch.cuda.current_stream().wait_stream(stream)
        self.graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(self.graph, stream=stream):
            self.step()

    def tokens(self, ids: Any, past: Any, limit: int, stopped: Callable[[], bool]) -> Iterator[Any]:
        if stopped():
            return
        self.prefill(ids, past)
        for index in range(limit):
            if stopped():
                return
            if index:
                self.graph.replay()
            token = self.token[0].cpu()
            yield token
            if token.item() in self.eos:
                return


def warm_long_prompt(models: Any, config: dict[str, Any]) -> None:
    """用重复的预热文本触发长序列算子编译，不缓存预热提示或客户资料。"""
    count = min(config.get("service_llm_prefill_warmup_tokens", 0),
                config.get("service_max_input_tokens", 0))
    if count <= 0:
        return
    try:
        with models.torch.inference_mode():
            ids, _ = models.llm_warmup
            prefix = ids.repeat(1, math.ceil(count / ids.shape[1]))[:, :count]
            past = models.llm(input_ids=prefix, use_cache=True, logits_to_keep=1).past_key_values
            models.llm(input_ids=ids, past_key_values=past, use_cache=True, logits_to_keep=1)
            models.torch.cuda.synchronize()
    except Exception:
        logger.exception("跳过长上下文预热")


def capture_decoder(models: Any, config: dict[str, Any]) -> GreedyGraph | None:
    if not config.get("service_llm_cuda_graph", False):
        return None
    try:
        if models.llm.config.model_type != "qwen3_5_text":
            return None
        with models.torch.inference_mode():
            capacity = config["service_max_input_tokens"] + config["service_max_output_tokens"]
            decoder = GreedyGraph(models.llm, capacity)
            if config.get("service_llm_grouped_decode", False):
                decoder.select(*models.llm_warmup, steps=config["llm_warmup_tokens"])
            else:
                decoder.capture(*models.llm_warmup)
            return decoder
    except Exception:
        logger.exception("CUDA Graph 自检失败，保留 Transformers 逐步解码")
        return None
