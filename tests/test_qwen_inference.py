"""启智单请求加速路径的隔离与回退。"""

from types import SimpleNamespace
from typing import Any

import pytest

from experiments.openi_latency.qwen_inference import (
    GreedyGraph,
    SystemPrefix,
    _adapt_delta,
    capture_decoder,
    enable_fla,
    grouped_decode,
)


def test_fla_keeps_delta_state_and_filters_unrelated_model_arguments() -> None:
    def kernel(q: int, k: int, v: int, *, initial_state: int, beta: float) -> float:
        return initial_state + q * k * v * beta

    adapted = _adapt_delta(kernel)
    assert adapted(1, 2, 3, initial_state=8, beta=0.5, position_ids=[0]) == 11
    assert not enable_fla(None, {})
    other = SimpleNamespace(llm=SimpleNamespace(config=SimpleNamespace(model_type="qwen3")))
    assert not enable_fla(other, {"service_llm_fla": True})


def test_prefix_reuses_only_identical_system_tokens_and_isolates_state() -> None:
    cache = SystemPrefix(64)
    system = "指令" * 64
    prompt = system + "动态备注和客户问题"
    ids = list(range(len(prompt)))
    offsets = [[i, i + 1] for i in ids]
    offsets[127][1] += 1  # 这个 token 跨过了系统指令的边界
    prefix = cache.select(prompt, system, ids, offsets)
    assert prefix == ids[:64]
    assert not cache.select(prompt, "缺失指令", ids, offsets)
    assert not cache.select(prompt, system[:10], ids, offsets)

    class Input:
        def __getitem__(self, index: tuple[slice, slice]) -> list[int]:
            return ids[index[1]]

    def model(input_ids: list[int], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(past_key_values={"state": input_ids})

    assert cache.prepare(model, Input(), prefix, warm=True) is None
    cache.prepare(model, Input(), prefix)["state"].append(999)
    ids[-1] += 1
    assert cache.prepare(model, Input(), cache.select(prompt, system, ids, offsets)) == {
        "state": prefix
    }
    ids[1] += 1
    assert cache.prepare(model, Input(), cache.select(prompt, system, ids, offsets)) == {
        "state": ids[:64]
    }
    assert (cache.hits, cache.builds) == (2, 2)


def test_decoder_obeys_eos_limit_and_interruption() -> None:
    class Decoder(GreedyGraph):
        def __init__(self) -> None:
            self.graph = SimpleNamespace(replay=self.step)
            self.eos = {3}
            self.value = 0

        def prefill(self, ids: Any, past: Any) -> None:
            self.value = 0
            self.step()

        def step(self) -> None:
            self.value += 1
            value = self.value
            self.token = [SimpleNamespace(cpu=lambda: SimpleNamespace(item=lambda: value))]

    decoder = Decoder()
    assert [i.item() for i in decoder.tokens(None, None, 10, lambda: False)] == [1, 2, 3]
    assert [i.item() for i in decoder.tokens(None, None, 2, lambda: False)] == [1, 2]
    stream = decoder.tokens(None, None, 10, lambda: stop)
    stop = False
    assert next(stream).item() == 1
    stop = True
    assert list(stream) == [] and decoder.value == 1
    assert capture_decoder(None, {}) is None
    assert capture_decoder(None, {"service_llm_cuda_graph": True}) is None


@pytest.mark.parametrize("matmul", [False, True])
def test_grouped_single_token_matches_repeated_kv_with_mask(matmul: bool) -> None:
    torch = pytest.importorskip("torch")
    module = SimpleNamespace(training=False, num_key_value_groups=4)
    query = torch.randn(1, 8, 1, 16)
    key, value = torch.randn(2, 1, 2, 13, 16)
    mask = (torch.arange(13) < 7).view(1, 1, 1, -1)
    expected = torch.nn.functional.scaled_dot_product_attention(
        query, key.repeat_interleave(4, 1), value.repeat_interleave(4, 1), mask
    )
    actual, _ = grouped_decode(module, query, key, value, mask, scaling=0.25, matmul=matmul)
    torch.testing.assert_close(actual, expected.transpose(1, 2))
    with pytest.raises(ValueError, match="single_token"):
        grouped_decode(module, query.expand(-1, -1, 2, -1), key, value, mask, scaling=0.25)
