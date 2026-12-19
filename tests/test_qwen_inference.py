"""启智单请求加速路径的隔离与回退。"""

from types import SimpleNamespace
from typing import Any

from experiments.openi_latency.qwen_inference import GreedyGraph, SystemPrefix, capture_decoder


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
